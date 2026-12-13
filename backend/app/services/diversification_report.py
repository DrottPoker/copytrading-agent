"""Evaluate the frozen Study D allocations on identical delayed paths."""

import json
from collections.abc import Iterable
from decimal import Decimal

from app.services.decision_history import canonical, digest
from app.services.decision_study import number
from app.services.diversification_study import RULES, SHARE, conditions, validate_plan
from app.services.ranking_study import ONE, ZERO, Row, replay_paths


def portfolio(paths: dict[str, list[Decimal]], weights: dict[str, Decimal]) -> Row:
    cash = ONE - sum(weights.values(), ZERO)
    peak = value = ONE
    drawdown = ZERO
    for sample in zip(*paths.values(), strict=True):
        value = cash + sum((weights[w] * v for w, v in zip(paths, sample, strict=True)), ZERO)
        peak = max(peak, value)
        drawdown = max(drawdown, ONE - value / peak)
    contributions = {w: weights[w] * (values[-1] - ONE) for w, values in paths.items()}
    largest = max(contributions, key=lambda w: abs(contributions[w]))
    return {
        "return": value - ONE,
        "maxDrawdown": drawdown,
        "cash": cash,
        "contributions": contributions,
        "largestSource": largest if contributions[largest] else None,
        "largestContribution": contributions[largest],
    }


def evaluate(study: Row, batches: Iterable[Row]) -> Row:
    plan = validate_plan(study)
    selected = study["selected"]
    paths, details, fingerprint = replay_paths(study, batches, addresses=selected)
    missing = {w: d["issues"] for w, d in details.items() if d["issues"]}
    results: Row = {"equal": None, "capped": None, "cashMatched": None}
    issues = []
    if missing:
        issues.append("incomplete_outcomes")
    if all(p["jointHours"] < RULES["minimumJointHours"] for p in plan["pairs"]):
        issues.append("insufficient_history")
    if not issues:
        series = dict(zip(selected, paths, strict=True))
        results["equal"] = portfolio(series, dict.fromkeys(selected, SHARE))
        results["capped"] = portfolio(series, {w: number(plan["weights"][w]) for w in selected})
        results["cashMatched"] = portfolio(
            series, dict.fromkeys(selected, SHARE * (ONE - number(plan["cash"])))
        )
    return {
        "start": study["start"],
        "end": study["end"],
        "manifest": digest(study),
        "observations": fingerprint,
        "history": {k: v for k, v in plan["history"].items() if k != "samples"},
        "activeHours": {w: len(samples) for w, samples in plan["history"]["samples"].items()},
        "selected": selected,
        "excluded": missing,
        "excludedShare": Decimal(len(missing)) / len(selected),
        "issues": issues,
        **{k: plan[k] for k in ("pairs", "clusters", "weights", "cash", "sparsePairs", "stress")},
        **results,
    }


def summarize(weeks: list[Row], name: str) -> Row:
    results = [week[name] for week in weeks]
    worst = min(weeks, key=lambda week: week[name]["return"])
    largest = max(weeks, key=lambda week: abs(week[name]["largestContribution"]))
    return {
        "meanWeeklyReturn": sum((r["return"] for r in results), ZERO) / len(results),
        "worstWeek": worst[name]["return"],
        "worstWeekStart": worst["start"],
        "maxWeeklyDrawdown": max(r["maxDrawdown"] for r in results),
        "largestContribution": largest[name]["largestContribution"],
        "largestSource": largest[name]["largestSource"],
        "largestSourceWeek": largest["start"],
    }


def report(files: Iterable[tuple[Row, Iterable[Row]]]) -> Row:
    weeks: list[Row] = []
    fixed = None
    for study, batches in files:
        if any(study["start"] < w["end"] and study["end"] > w["start"] for w in weeks):
            raise ValueError("Study weeks overlap")
        result = evaluate(study, batches)
        if fixed is not None and conditions(study) != fixed:
            raise ValueError("Study conditions differ")
        fixed = conditions(study)
        weeks.append(result)
    if not weeks:
        raise ValueError("Supply at least one frozen Study D week")
    weeks.sort(key=lambda w: w["start"])
    paired = sum(not w["issues"] for w in weeks)
    summary = None
    if paired == len(weeks):
        summary = {name: summarize(weeks, name) for name in ("equal", "capped", "cashMatched")}
        for key, other in (
            ("cappedMinusEqual", "equal"),
            ("cappedMinusCashMatched", "cashMatched"),
        ):
            summary[key] = {
                k: summary["capped"][k] - summary[other][k]
                for k in ("meanWeeklyReturn", "worstWeek", "maxWeeklyDrawdown")
            }
    return json.loads(
        canonical(
            {
                "protocol": RULES,
                "conditions": fixed,
                "pairedWeeks": paired,
                "weeks": weeks,
                "comparisons": summary,
            }
        )
    )
