"""Study E uses one tape and a separate frozen selection at each capital tier."""

import json
from decimal import Decimal as D

import pytest

from app.cli import ranking_study as cli
from app.cli.decision_study import append
from app.services.ranking_study import HOUR, WEEK
from app.services.selection_report import evaluate, report
from app.services.selection_study import TierSlot, freeze, screen, validate_plan

from .test_diversification_study import PRIOR, past
from .test_ranking_study import POOL, START, STEP, batch, fill, header


def trades(start, *, exit_price="110"):
    for i in range(WEEK // STEP):
        row = batch(i, start, mark=exit_price if i == 2 else "100")
        if i < 2:
            for j, w in enumerate(POOL[:20]):
                size = "0.6" if j < 10 else "0.2"
                event = dict(
                    fill(start + i * STEP + 1, closing=bool(i)),
                    size=size,
                    startPosition=size if i else "0",
                )
                if j < 10:
                    event.update(
                        side="B" if i else "A",
                        dir="Close Short" if i else "Open Short",
                        startPosition="-0.6" if i else "0",
                    )
                row["wallets"][w]["fills"] = [event]
        yield row
    yield {"through": start + WEEK, "observed": start + WEEK + 1}


def frozen(start=START, minimum="10"):
    study = header(start)
    before = start - WEEK - HOUR
    families = {POOL[0]: "first", POOL[1]: "first"}
    study["selection"] = freeze(study, header(before), trades(before), D(minimum), families)
    return study


def test_freeze_changes_eligibility_by_executable_capital_and_preserves_score_ties():
    h = frozen()
    plan = validate_plan(h)
    small = plan["tiers"]["250"]
    assert small["selected"] == dict.fromkeys(["score", "shrunk", "cost"], POOL[:10])
    assert small["excluded"][POOL[10]] == ["no_copied_entry"]
    assert plan["history"]["samples"]["250"][POOL[10]]["skippedIncreases"] == 1
    large = plan["tiers"]["1000"]
    assert large["selected"]["score"] == POOL[:10]
    assert large["selected"]["cost"] == large["selected"]["shrunk"] == POOL[10:20]
    assert large["excluded"] == {POOL[-1]: ["no_copied_entry"]}
    first = large["scores"][POOL[0]]
    assert D(first["cost"]) == D("0.00126")
    assert D(first["net"]) == D("-0.06126")
    assert D(first["weight"]) == D("0.25")
    assert D(first["shrunk"]) == D("0.75") * D(large["groupMean"]) + D("0.25") * D(first["net"])
    large["selected"]["cost"].reverse()
    with pytest.raises(ValueError, match="inconsistent"):
        validate_plan(h)


def test_opening_days_and_funding_debits_change_scores_without_rewarding_credits():
    rows = {
        w: {"issues": [], "return": "0", "entryDays": 1, "cost": "0.02", "funding": "0"}
        for w in POOL
    }
    rows[POOL[0]].update({"return": "0.1", "funding": "-0.01"})
    rows[POOL[1]].update({"return": "0.1", "entryDays": 3})
    rows[POOL[2]]["funding"] = "0.01"
    result = screen(header(), rows)
    assert result["selected"]["cost"] == POOL[1:11]
    assert result["selected"]["shrunk"][:2] == [POOL[1], POOL[0]]
    assert result["scores"][POOL[1]]["weight"] == D("0.5")


def test_floor_does_not_block_reductions_or_keep_old_side_on_reversal():
    slot = TierSlot(D(100), D(0), start=START, budget=D(100), minimum=D(10))
    slot.held = {"BTC": D("0.005")}
    slot.marks = {"BTC": D(100)}
    assert slot.execution_target({"BTC": D("0.0049")}) == {"BTC": D("0.0049")}
    assert slot.execution_target({"BTC": D("0.0059")}) == slot.held
    assert slot.execution_target({"BTC": D("-0.0009")}) == {}
    assert slot.execution_target({"BTC": D("-0.001")}) == {"BTC": D("-0.001")}
    assert slot.skipped == 2
    slot.attribute(START - 10, START + 20)
    assert sorted(slot.exposure["utcHour"].values()) == [5, 10]


def test_missing_history_late_data_and_incomplete_forward_selection():
    h = header()
    prior = header(PRIOR)
    with pytest.raises(ValueError, match="cutoff"):
        freeze(h, prior, [*past(), {"observed": START}], D(10), {})
    with pytest.raises(ValueError, match="end record"):
        freeze(h, prior, [], D(10), {})
    h["selection"] = freeze(h, prior, past(), D(10), {})
    result = report([(h, trades(START))])
    assert result["weeks"][0]["tiers"]["250"]["issues"] == ["insufficient_history"]
    assert not any(result["comparisons"].values())
    rows = list(trades(START))
    del rows[4]["wallets"][POOL[10]]
    result = report([(frozen(), rows)])
    assert result["pairedWeeks"] == {"250": 1, "1000": 0, "10000": 0}
    assert result["comparisons"]["1000"] is None
    tier = result["weeks"][0]["tiers"]["1000"]
    assert tier["excluded"] == {POOL[10]: ["missing_wallet"]}
    assert D(tier["excludedShare"]) == D("0.05")
    assert tier["results"] is None


def test_report_replays_chain_offline_and_attributes_realized_exposure(tmp_path, monkeypatch):
    h = frozen()
    path = tmp_path / "input.study.jsonl"
    previous = append(path, h)
    for row in trades(START, exit_price="90"):
        previous = append(path, row, previous)
    monkeypatch.setattr(cli, "get_settings", lambda: pytest.fail("offline report"))
    output = tmp_path / "result.ranking.json"
    monkeypatch.setattr(
        "sys.argv", ["cli", "report", str(path), "--selection", "--output", str(output)]
    )
    cli.main()
    data = json.loads(output.read_text())
    tiers = data["weeks"][0]["tiers"]
    assert tiers["250"]["results"]["score"]["return"] == tiers["250"]["results"]["cost"]["return"]
    score = tiers["1000"]["results"]["score"]
    assert D(score["return"]) == D("0.05886")
    assert D(score["netPnlUsd"]) == D("58.86")
    assert D(score["executionCostUsd"]) == D("1.14")
    assert D(score["traded"]) == D("1.14")
    shares = score["exposureShares"]
    assert shares["direction"] == {"short": "1"} and shares["market"] == {"BTC": "1"}
    assert shares["family"] == {"first": "0.2", "unknown": "0.8"}
    assert shares["utcHour"] == {str(START // HOUR % 24): "1"}
    assert D(data["comparisons"]["1000"]["cost_minus_score"]["mean"]["return"]) < 0
    with pytest.raises(ValueError, match="Study E"):
        evaluate(header(), [])


def test_paired_rejection_requires_successive_complete_weeks_and_fixed_conditions():
    start = START + WEEK + HOUR
    a, b = frozen(), header(start)
    b["selection"] = freeze(b, a, trades(START), D(10), a["selection"]["families"])
    with pytest.raises(ValueError, match="conflicts"):
        report([(a, trades(START, exit_price="90")), (b, trades(start))])
    result = report([(b, trades(start)), (a, trades(START))])
    assert result["weeks"][0]["start"] == START
    pairs = result["comparisons"]["1000"]
    assert pairs["shrunk_minus_cost"]["reject"]
    assert not pairs["cost_minus_score"]["reject"]
    with pytest.raises(ValueError, match="Overlapping"):
        report([(a, trades(START)), (a, [])])
    with pytest.raises(ValueError, match="differ"):
        report([(a, trades(START)), (frozen(start, "12"), trades(start))])

    later = start + WEEK
    gap = report([(a, trades(START)), (frozen(later), trades(later))])
    assert not gap["comparisons"]["1000"]["shrunk_minus_cost"]["reject"]
