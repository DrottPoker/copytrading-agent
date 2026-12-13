"""Forward-only allocation and risk comparisons on local tapes."""

from copy import deepcopy
from decimal import Decimal as D

import pytest

from app.cli import ranking_study as cli
from app.cli.decision_study import append
from app.services.diversification_report import evaluate, portfolio, report
from app.services.diversification_study import (
    CAP,
    MIN_HOURS,
    allocation,
    common_loss,
    compare_pair,
    history,
    validate_plan,
)
from app.services.ranking_study import HOUR, WEEK, protocol

from .test_ranking_study import POOL, START, STEP, batch, fill, header, week

PRIOR = START - WEEK - HOUR


def past(start=PRIOR):
    for i in range(WEEK // STEP):
        hour = i * STEP // HOUR
        row = batch(i, start, mark=str(100 + hour % 2))
        if i == 0:
            for w in POOL[:4]:
                row["wallets"][w]["fills"] = [fill(start + 1)]
            row["wallets"][POOL[4]]["fills"] = [dict(fill(start + 1), side="A", dir="Open Short")]
        if i and i * STEP % HOUR == 0:
            row["rates"] = {str(start + hour * HOUR): {"BTC": "0"}}
        yield row
    yield {"through": start + WEEK, "observed": start + WEEK + 1}


def frozen(start=START):
    study = header(start)
    before = start - WEEK - HOUR
    evidence = history(study, header(before), past(before))
    study["diversification"] = allocation(study, evidence)
    return study


def path(coin, *, side=1, n=MIN_HOURS, shift=0, flat=False):
    return {
        str(i + shift): {
            "return": str(0 if flat else (i % 2) * side),
            "exposure": {coin: str(side)},
        }
        for i in range(n)
    }


def test_only_overlapping_hours_count_and_signed_overlap_distinguishes_hedges():
    a = path("BTC")
    opposite = compare_pair(a, path("BTC", side=-1))
    assert opposite["oppositeSide"] == opposite["marketOverlap"] == 1
    assert opposite["oppositeSideHoursByMarket"] == {"BTC": MIN_HOURS}
    assert opposite["sameSideHours"] == 0
    assert opposite["signedOverlap"] == -1 and not opposite["linked"]
    cross = compare_pair(a, path("ETH"))
    assert cross["linked"] and cross["marketOverlap"] == 0
    assert cross["correlation"] == 1 and cross["shrunkCorrelation"] == D(2) / 3
    sparse = compare_pair(a, path("BTC", shift=1))
    assert sparse["jointHours"] == 47 and sparse["correlation"] is None and not sparse["linked"]
    flat = compare_pair(a, path("BTC", flat=True))
    assert flat["correlation"] is None and flat["linked"]


def test_multiple_shared_markets_count_once_per_hour_and_use_signed_notional():
    a = {"0": {"return": "0", "exposure": {"BTC": "0.7", "ETH": "0.3"}}}
    b = {"0": {"return": "0", "exposure": {"BTC": "0.5", "ETH": "-0.5"}}}
    row = compare_pair(a, b)
    assert row["sharedMarketHours"] == row["sameSideHours"] == row["oppositeSideHours"] == 1
    assert row["marketOverlap"] == D("0.8")
    assert row["signedOverlap"] == D("0.2")
    assert row["sameSideHoursByMarket"] == {"BTC": 1}


def test_freeze_uses_only_preselection_marks_and_caps_connected_groups():
    h = frozen()
    plan = validate_plan(h)
    assert len(plan["pairs"]) == 45
    assert plan["clusters"][0]["members"] == POOL[:4]
    assert D(plan["clusters"][0]["weight"]) == CAP
    assert D(plan["cash"]) == D("0.15")
    assert D(plan["weights"][POOL[4]]) == D("0.1")
    assert plan["sparsePairs"] == 35
    assert plan["history"]["samples"][POOL[0]]["0"]["return"] == "0.01"
    assert D(plan["stress"]["equalLoss"]) == D("0.08")
    assert D(plan["stress"]["cappedLoss"]) == D("0.065")
    plan["weights"][POOL[0]] = "0.1"
    with pytest.raises(ValueError, match="inconsistent"):
        validate_plan(h)


def test_transitive_links_never_enlarge_the_budget_and_stress_gives_no_unknown_hedge():
    h = frozen()
    evidence = h["diversification"]["history"]
    a, b, c = POOL[:3]
    evidence["samples"] = {w: {} for w in POOL[:10]}
    # A and B share exposure. B and C move together. A has a flat return.
    evidence["samples"].update({a: path("BTC", flat=True), b: path("BTC"), c: path("ETH")})
    plan = allocation(h, evidence)
    assert plan["clusters"][0]["members"] == [a, b, c]
    assert sum(D(plan["weights"][w]) for w in [a, b, c]) <= CAP
    assert sum(map(D, plan["weights"].values())) + D(plan["cash"]) == 1
    assert common_loss({a: path("BTC"), b: path("ETH", side=-1)}, {a: D("0.5"), b: D("0.5")}) == 0
    assert common_loss({a: path("BTC"), b: {}}, {a: D("0.5"), b: D("0.5")}) == D("0.10")


def test_late_stale_incomplete_or_incompatible_history_is_rejected():
    h = header()
    prior = header(PRIOR)
    with pytest.raises(ValueError, match="before selection"):
        history(h, header(START - WEEK), [])
    with pytest.raises(ValueError, match="before selection"):
        history(h, header(PRIOR - 24 * HOUR), [])
    with pytest.raises(ValueError, match="cutoff"):
        history(h, prior, [*past(), {"observed": START - 2000}])
    with pytest.raises(ValueError, match="end record"):
        history(h, prior, list(past())[:-1])
    prior["ranking"] = protocol(prior, fee_bps=D(8), slippage_bps=D(5))
    with pytest.raises(ValueError, match="differ"):
        history(h, prior, past())
    with pytest.raises(ValueError, match="Study D"):
        evaluate(h, week())


def test_no_data_cannot_supply_a_diversification_gain():
    h = header()
    empty = history(h, header(PRIOR), [dict(row, wallets={}) for row in past()])
    assert len(empty["issues"]) == 10
    h["diversification"] = allocation(h, empty)
    result = report([(h, week())])
    assert result["weeks"][0]["issues"] == ["insufficient_history"]
    assert result["pairedWeeks"] == 0 and result["comparisons"] is None


def test_offline_hash_chain_replays_one_shared_week_and_separates_cash_effect(
    tmp_path, monkeypatch
):
    h = frozen()
    path = tmp_path / "div.study.jsonl"
    prev = append(path, h)
    for row in week():
        prev = append(path, row, prev)
    monkeypatch.setattr(cli, "get_settings", lambda: pytest.fail("Unexpected external access"))
    result = cli.offline([path], diversification=True)
    data = result["weeks"][0]
    assert D(data["equal"]["return"]) == D("-0.02018")
    assert D(data["capped"]["return"]) == D("-0.2018") * D("0.0625")
    assert D(data["cashMatched"]["return"]) == D("-0.02018") * D("0.85")
    assert D(data["cashMatched"]["cash"]) == D(data["capped"]["cash"])
    assert data["capped"]["largestSource"] == POOL[0]
    assert D(data["capped"]["largestContribution"]) == D(data["capped"]["return"])
    assert D(result["comparisons"]["cappedMinusEqual"]["worstWeek"]) > 0
    assert D(result["comparisons"]["cappedMinusCashMatched"]["maxWeeklyDrawdown"]) < 0
    append(path, batch(0, START + WEEK), prev)
    assert cli.offline([path], diversification=True) == result


def test_missing_forward_wallet_blocks_paired_summary_and_no_rank_is_promoted():
    h = frozen()
    other = frozen(START + WEEK + HOUR)
    result = report([(other, []), (h, week())])
    assert result["pairedWeeks"] == 1 and result["comparisons"] is None
    rows = week()
    rows[2]["marks"].clear()
    metrics = evaluate(h, rows)
    assert metrics["excludedShare"] == D("0.1")
    assert metrics["capped"] is metrics["cashMatched"] is metrics["equal"] is None
    assert metrics["selected"] == POOL[:10]
    with pytest.raises(ValueError, match="overlap"):
        report([(h, rows), (deepcopy(h), rows)])


def test_summary_uses_the_worst_complete_week_and_independent_weekly_starts():
    second = START + WEEK + HOUR
    result = report([(frozen(second), past(second)), (frozen(), week())])
    assert result["pairedWeeks"] == 2
    first, last = result["weeks"]
    assert first["start"] == START and last["start"] == second
    for role in ("equal", "capped", "cashMatched"):
        summary = result["comparisons"][role]
        assert summary["worstWeekStart"] == START
        assert summary["worstWeek"] == first[role]["return"]
        assert (
            D(summary["meanWeeklyReturn"])
            == (D(first[role]["return"]) + D(last[role]["return"])) / 2
        )


def test_portfolio_uses_simultaneous_values_and_signed_contributions():
    metrics = portfolio(
        {"a": [D(1), D(0), D(2)], "b": [D(1), D(2), D(0)]}, {"a": D("0.25"), "b": D("0.25")}
    )
    assert metrics["maxDrawdown"] == metrics["return"] == 0
    assert metrics["cash"] == D("0.5")
    assert metrics["contributions"] == {"a": D("0.25"), "b": D("-0.25")}
