"""Study E. Compare frozen screens on a common held-out tape at each budget."""

import json
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from itertools import pairwise

from app.services.decision_history import canonical, digest
from app.services.decision_study import number
from app.services.ranking_study import (
    HOUR,
    SLOTS,
    ZERO,
    Row,
    conditions,
    difference,
    mean,
    portfolio,
    replay_books,
)
from app.services.selection_study import RULES, TIERS, factories, validate_plan

PAIRS = (("cost", "score"), ("shrunk", "cost"), ("shrunk", "score"))


def concentration(details: Row, families: Row) -> Row:
    weights: dict[str, dict[str, Decimal]] = {
        axis: defaultdict(Decimal)
        for axis in ("wallet", "family", "market", "direction", "utcHour")
    }
    for w, row in details.items():
        for axis, groups in row["exposure"].items():
            for group, value in groups.items():
                weights[axis][group] += value
        gross = sum(row["exposure"]["market"].values(), ZERO)
        weights["wallet"][w] = gross
        weights["family"][families.get(w, "unknown")] += gross
    total = sum(weights["wallet"].values(), ZERO)
    return {
        axis: {k: v / total for k, v in groups.items()} if total else None
        for axis, groups in weights.items()
    }


def outcome(
    picks: list[str], paths: dict[str, list[Decimal]], details: Row, families: Row, tier: str
) -> Row:
    picks = sorted(picks)
    results = portfolio([paths[w] for w in picks], list(range(SLOTS)))
    if results is None:
        raise ValueError("Missing selected path")
    selected = {w: details[w] for w in picks}
    totals = {
        k: sum((d[k] for d in selected.values()), ZERO) / SLOTS
        for k in ("traded", "cost", "funding")
    }
    return {
        **results,
        **totals,
        "netPnlUsd": results["return"] * Decimal(tier),
        "executionCostUsd": totals["cost"] * Decimal(tier),
        "skippedIncreases": sum(d["skippedIncreases"] for d in selected.values()),
        "inactiveSlots": sum(not d["traded"] for d in selected.values()),
        "exposureShares": concentration(selected, families),
    }


def evaluate(study: Row, batches: Iterable[Row]) -> Row:
    plan = validate_plan(study)
    selected = {
        tier: {w for group in screen["selected"].values() if group for w in group}
        for tier, screen in plan["tiers"].items()
    }
    ranked = sorted(set().union(*selected.values()))
    books, fingerprint = replay_books(
        study, batches, ranked, factories(study, number(plan["minimumUsd"]))
    )
    tiers = {}
    for tier, (paths, details) in books.items():
        screen = plan["tiers"][tier]
        picks = screen["selected"]
        members = selected[tier]
        excluded = {w: details[w]["issues"] for w in sorted(members) if details[w]["issues"]}
        issues = []
        if not all(picks.values()):
            issues.append("insufficient_history")
        if excluded:
            issues.append("incomplete_outcomes")
        results = {}
        if not issues:
            series = dict(zip(ranked, paths, strict=True))
            results = {
                name: outcome(group, series, details, plan["families"], tier)
                for name, group in picks.items()
            }
        tiers[tier] = {
            "selection": screen,
            "issues": issues,
            "excluded": excluded,
            "excludedShare": Decimal(len(excluded)) / len(members),
            "results": results or None,
        }
    return {
        "start": study["start"],
        "end": study["end"],
        "manifest": digest(study),
        "observations": fingerprint,
        "tiers": tiers,
        "history": {k: v for k, v in plan["history"].items() if k != "samples"},
    }


def comparison(weeks: list[Row], tier: str, candidate: str, control: str) -> Row:
    deltas = []
    rejected = False
    last_failure = None
    for week in weeks:
        results = week["tiers"][tier]["results"]
        delta = difference(results[candidate], results[control])
        deltas.append(delta)
        if delta["return"] <= ZERO:
            if last_failure is not None and week["start"] - last_failure <= 24 * HOUR:
                rejected = True
            last_failure = week["end"]
        else:
            last_failure = None
    return {"weekly": deltas, "mean": mean(deltas), "reject": rejected}


def report(files: Iterable[tuple[Row, Iterable[Row]]]) -> Row:
    weeks: list[Row] = []
    fixed = None
    for study, batches in files:
        if any(study["start"] < w["end"] and study["end"] > w["start"] for w in weeks):
            raise ValueError("Overlapping forward weeks")
        result = evaluate(study, batches)
        plan = study["selection"]
        settings = {
            **conditions(study),
            "minimumUsd": plan["minimumUsd"],
            "familyMapHash": digest(plan["families"]),
        }
        if fixed is not None and settings != fixed:
            raise ValueError("Study conditions differ")
        fixed = settings
        weeks.append(result)
    if not weeks:
        raise ValueError("Supply at least one frozen Study E week")
    weeks.sort(key=lambda w: w["start"])
    for previous, current in pairwise(weeks):
        history = current["history"]
        if history["start"] < previous["end"] and any(
            history[k] != previous[k] for k in ("start", "end", "manifest", "observations")
        ):
            raise ValueError("Selection history conflicts with the preceding forward week")
    paired = {t: sum(not w["tiers"][t]["issues"] for w in weeks) for t in TIERS}
    summary = {
        tier: {f"{a}_minus_{b}": comparison(weeks, tier, a, b) for a, b in PAIRS}
        if paired[tier] == len(weeks)
        else None
        for tier in TIERS
    }
    return json.loads(
        canonical(
            {
                "protocol": RULES,
                "conditions": fixed,
                "weeks": weeks,
                "pairedWeeks": paired,
                "comparisons": summary,
            }
        )
    )
