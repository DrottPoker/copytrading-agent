"""Descriptive comparisons on the same closed observation tape as the trial."""

from collections.abc import Iterator
from decimal import Decimal
from itertools import pairwise

from app.services import selection_study
from app.services.decision_study import number
from app.services.ranking_study import ONE, SLOTS, ZERO, Factory, Row, Slot, replay_books

type Weights = dict[str, Decimal]


def allocations(header: Row, tier: str) -> dict[str, Weights]:
    def equal(wallets: list[str] | None) -> Weights:
        return dict.fromkeys(wallets or [], ONE / SLOTS)

    score = equal(header["selected"])
    if "selection" in header:
        picks = header["selection"]["tiers"][tier]["selected"]
        return {key: equal(picks[key]) for key in ("shrunk", "cost", "score")}
    if "diversification" in header:
        plan = header["diversification"]
        capped = {w: number(v) for w, v in plan["weights"].items()}
        invested = sum(capped.values(), ZERO)
        return {
            "capped": capped,
            "equal": score,
            "cashMatched": dict.fromkeys(score, invested / SLOTS),
        }
    return {"top": score, "next": equal(header["ranking"]["ranked"][SLOTS : 2 * SLOTS])}


def arm(details: Row, weights: Weights, capital: Decimal) -> Row:
    # Private membership is needed for consecutive-week replacement counts.
    result: Row = {"members": sorted(weights)}
    if not weights or any(details[w]["issues"] for w in weights):
        return result

    def weighted(key: str) -> Decimal:
        return sum((weight * details[w][key] for w, weight in weights.items()), ZERO)

    return {
        **result,
        "net": weighted("return"),
        "fundingUsd": capital * weighted("funding"),
        "costUsd": capital * weighted("cost"),
        "cash": ONE - sum(weights.values(), ZERO),
        "inactive": sum(details[w]["traded"] == 0 for w in weights),
    }


def random_reference(rules: Row, details: Row) -> Row:
    ranked = [details[w].get("return") for w in rules["ranked"]]
    draws = rules["draws"]
    valid = 0
    total = ZERO
    for indices in draws:
        if all(ranked[i] is not None for i in indices):
            valid += 1
            total += sum((ranked[i] for i in indices), ZERO) / SLOTS
    return {
        "planned": len(draws),
        "valid": valid,
        "net": total / valid if valid and valid == len(draws) else None,
    }


def weekly(header: Row, batches: Iterator[Row], fingerprint: str) -> Row:
    rules = header["ranking"]
    ranked = rules["ranked"]
    factories: dict[str, Factory] = {"1000": Slot}
    if "selection" in header:
        factories = selection_study.factories(header, number(header["selection"]["minimumUsd"]))
    books, observed = replay_books(header, batches, ranked, factories)
    if observed != fingerprint:
        raise ValueError("Inconsistent diagnostic observations")
    unselected = set(ranked) - set(header["selected"])
    result = {}
    for tier, (_, details) in books.items():
        valid = {w for w in ranked if not details[w]["issues"]}
        arms = allocations(header, tier)
        result[tier] = {
            "eligible": len(ranked),
            "covered": len(valid),
            "unselected": len(unselected),
            "unselectedCovered": len(unselected & valid),
            "screened": len(header["selection"]["tiers"][tier]["scores"])
            if "selection" in header
            else None,
            "arms": {k: arm(details, weights, Decimal(tier)) for k, weights in arms.items()},
            "random": random_reference(rules, details) if "top" in arms else None,
        }
    return result


def summarize_arm(rows: list[Row]) -> Row:
    changes = [
        len(set(current["members"]) - set(prior["members"]))
        for prior, current in pairwise(rows)
        if current["members"] and prior["members"]
    ]
    completed = sum("net" in row for row in rows)
    return {
        "complete": completed,
        "replacements": sum(changes),
        "transitions": len(changes),
        **{
            key: sum((number(r[key]) for r in rows), ZERO) / len(rows)
            if completed == len(rows)
            else None
            for key in ("net", "fundingUsd", "costUsd", "cash", "inactive")
        },
    }


def summarize(weeks: list[Row]) -> Row | None:
    """Whitelist aggregates only. Older weekly records have no full-universe replay."""
    if not weeks or any(not w.get("diagnostics") for w in weeks):
        return None
    result: Row = {}
    for tier in weeks[0]["diagnostics"]:
        rows = [w["diagnostics"][tier] for w in weeks]
        draws = [r["random"] for r in rows if r["random"]]
        result[tier] = {
            "weeks": len(rows),
            "screened": sum(r["screened"] for r in rows)
            if rows[0]["screened"] is not None
            else None,
            **{
                key: sum(r[key] for r in rows)
                for key in ("eligible", "covered", "unselected", "unselectedCovered")
            },
            "arms": {key: summarize_arm([r["arms"][key] for r in rows]) for key in rows[0]["arms"]},
            "random": {
                "planned": sum(d["planned"] for d in draws),
                "valid": sum(d["valid"] for d in draws),
                "net": sum((number(d["net"]) for d in draws), ZERO) / len(rows)
                if len(draws) == len(rows) and all(d["net"] is not None for d in draws)
                else None,
            }
            if draws
            else None,
        }
    return result
