"""Predeclared weekly inference. This module has no trading or deployment actions."""

import random
from collections.abc import Sequence
from decimal import Decimal
from itertools import pairwise
from math import ceil, floor

from app.services.decision_study import number
from app.services.ranking_study import HOUR, WEEK, ZERO, Row
from app.services.research_diagnostics import summarize

PRIMARY = {
    "A": "top10_minus_ranks11to20",
    "B": "waiting_minus_control_net_return",
    "C24": "timeout_minus_control_worst_24h",
    "C72": "timeout_minus_control_worst_24h",
    "D": "capped_minus_equal_worst_week",
    "E": "shrunk_minus_cost_1000",
}
MIN_WEEKS = 12
HOLDOUT = 4
GAP = MIN_WEEKS + 1
TOTAL = GAP + HOLDOUT + 1
MIN_CLOSED = 100
SCENARIOS = ("base", "doubleSlippage", "delay", "liquidity")
RULES: Row = {
    "version": "review-v1",
    "weeks": MIN_WEEKS,
    "holdout": HOLDOUT,
    "gap": 1,
    "warmup": 1,
    "minClosed": MIN_CLOSED,
    "draws": 5000,
    "blockLengths": [1, 2, 4],
    "confidence": "0.95",
    "seed": 7,
    "intervalSeconds": 300,
    "scenarios": list(SCENARIOS),
    "passive": "expanding_volatility_matched_BTC_mark",
    "maxExcluded": "0.10",
    "maxIntervalWidth": "0.05",
}
ENGINEERING = [
    "ledger_reconciliation",
    "recovery_drill",
    "fresh_exchange_reconciliation",
    "alert_delivery",
    "rejection_stale_mark_disconnect_pending_and_close_all_drills",
    "observed_execution_stress",
    "human_authorization",
]


def stage(index: int) -> str:
    if index == 0:
        return "warmup"
    if index == GAP:
        return "gap"
    return "validation" if index < GAP else "holdout"


def statistic(candidate: Sequence[Decimal], control: Sequence[Decimal], worst: bool) -> Decimal:
    if worst:
        return min(candidate) - min(control)
    return (sum(candidate, ZERO) - sum(control, ZERO)) / len(candidate)


def intervals(weeks: list[Row], *, worst: bool, trials: int) -> Row:
    """Resample calendar blocks, never individual wallets or treatment arms."""
    size = len(weeks)
    pairs = [(number(w["candidate"]), number(w["control"])) for w in weeks]
    result = {}
    for length in RULES["blockLengths"]:
        rng = random.Random(RULES["seed"] + length)
        draws = []
        for _ in range(RULES["draws"]):
            indices: list[int] = []
            while len(indices) < size:
                start = rng.randrange(size)
                indices.extend((start + j) % size for j in range(length))
            a, b = zip(*(pairs[i] for i in indices[:size]), strict=True)
            draws.append(statistic(a, b, worst))
        draws.sort()
        tail = 0.025 / trials
        result[str(length)] = {
            "low": draws[floor(tail * len(draws))],
            "high": draws[ceil((1 - tail) * len(draws)) - 1],
        }
    return result


def stress_loss(weeks: list[Row], scenario: str, capital: Decimal) -> Decimal:
    # Each new week starts flat with the original budget. Track cumulative dollar losses.
    pnl = peak = loss = ZERO
    for week in weeks:
        data = week["stress"][scenario]
        loss = max(loss, peak - pnl - number(data["low"]), number(data["drawdown"]))
        peak = max(peak, pnl + number(data["high"]))
        pnl += number(data["candidate"])
    return loss * capital


def review(protocol: Row, rows: list[Row]) -> Row:
    """Release the reserved block only after the entire frozen schedule closes."""
    if len(rows) != TOTAL or any(
        w["end"] - w["start"] != WEEK
        or (i and not 0 <= w["start"] - rows[i - 1]["end"] <= 24 * HOUR)
        for i, w in enumerate(rows)
    ):
        raise ValueError("Incomplete, overlapping or discontinuous trial")
    weeks = rows[1:GAP]
    final = rows[GAP + 1 :]
    scored = weeks + final
    reasons = []
    closed = sum(w["closed"] for w in weeks)
    if closed < MIN_CLOSED:
        reasons.append("too_few_closed_lifecycles")
    if len({w["regime"] for w in weeks}) < 2:
        reasons.append("limited_market_regimes")
    if any(number(w["excluded"]) > number(RULES["maxExcluded"]) for w in scored):
        reasons.append("low_coverage")
    if any(w["passive"] is None for w in scored):
        reasons.append("unmatched_passive_risk")
    worst = protocol["kind"] == "D"
    trials = protocol["trialNumber"]
    ci = intervals(weeks, worst=worst, trials=trials)
    if any(v["low"] <= 0 for v in ci.values()):
        reasons.append("uncertain_increment")
    if any(v["high"] - v["low"] > number(RULES["maxIntervalWidth"]) for v in ci.values()):
        reasons.append("wide_interval")
    if RULES["draws"] < 40 * trials:
        reasons.append("insufficient_bootstrap_resolution")

    def effect(sample: list[Row]) -> Decimal:
        return statistic(
            [number(w["candidate"]) for w in sample], [number(w["control"]) for w in sample], worst
        )

    def average(sample: list[Row], key: str) -> Decimal:
        return sum((number(w[key]) for w in sample), ZERO) / len(sample)

    if protocol["kind"] == "E" and any(
        number(left["candidate"]) <= number(left["control"])
        and number(right["candidate"]) <= number(right["control"])
        for sample in (weeks, final)
        for left, right in pairwise(sample)
    ):
        reasons.append("successive_selection_failures")
    if average(weeks, "candidate") <= 0 or effect(weeks) <= 0:
        reasons.append("no_validation_gain")
    if average(final, "candidate") <= 0 or effect(final) <= 0:
        reasons.append("failed_holdout")
    best_index = max(range(len(scored)), key=lambda i: number(scored[i]["candidate"]))
    reduced = scored[:best_index] + scored[best_index + 1 :]
    if effect(reduced) <= 0 or average(reduced, "candidate") <= 0:
        reasons.append("best_week_dependency")
    wallets = sorted({w for row in scored for w in row["contributions"]})
    best = max(wallets, key=lambda w: sum(number(row["contributions"].get(w, 0)) for row in scored))
    without = [
        {
            k: number(row[k]) - number(row[field].get(best, 0))
            for k, field in (("candidate", "contributions"), ("control", "controlContributions"))
        }
        for row in scored
    ]
    if effect(without) <= 0 or average(without, "candidate") <= 0:
        reasons.append("best_wallet_dependency")
    capital = number(protocol["capitalUsd"])
    losses = {key: stress_loss(scored, key, capital) for key in SCENARIOS}
    if max(losses.values()) > number(protocol["lossBudgetUsd"]):
        reasons.append("loss_budget_exceeded")
    for key in SCENARIOS[1:]:
        stressed = [w["stress"][key] for w in scored]
        if effect(stressed) <= 0 or average(stressed, "candidate") <= 0:
            reasons.append(key + "_failed")
    verdict = "continue_paper"
    if any(
        r in reasons
        for r in (
            "no_validation_gain",
            "failed_holdout",
            "loss_budget_exceeded",
            "successive_selection_failures",
        )
    ):
        verdict = "simplify"
    elif not reasons:
        verdict = "engineering_review"
    return {
        "verdict": verdict,
        "diagnostics": {"validation": summarize(weeks), "holdout": summarize(final)},
        "reasons": reasons,
        "closed": closed,
        "candidate": average(weeks, "candidate"),
        "control": average(weeks, "control"),
        "cash": ZERO,
        "passive": average(weeks, "passive")
        if all(w["passive"] is not None for w in weeks)
        else None,
        "difference": effect(weeks),
        "intervals": ci,
        "holdoutDifference": effect(final),
        "holdoutNet": average(final, "candidate"),
        "lossesUsd": losses,
        "maxExcluded": max(number(w["excluded"]) for w in scored),
        "regimes": sorted({w["regime"] for w in weeks}),
        "worstP95Ms": max(
            (w["p95ReceiptMs"] for w in scored if w.get("p95ReceiptMs") is not None), default=None
        ),
        "stressDifferences": {
            key: effect([w["stress"][key] for w in scored]) for key in SCENARIOS[1:]
        },
        "withoutBestWeek": effect(reduced),
        "withoutBestWallet": effect(without),
        "bestWeekStart": scored[best_index]["start"],
        "bestWallet": best,
    }
