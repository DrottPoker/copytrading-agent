"""Study E. Freeze three selection rules using only earlier delayed copy outcomes."""

import json
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from functools import partial

from app.services.decision_history import canonical
from app.services.decision_study import number
from app.services.ranking_study import (
    HOUR,
    SLOTS,
    WEEK,
    ZERO,
    Factory,
    Row,
    Slot,
    conditions,
    cutoff,
    eligibility,
    prior_books,
    validate,
)

TIERS = ("250", "1000", "10000")
PRIOR_DAYS = 3
RULES = {
    "version": "selection-v1",
    "capitalUsd": list(TIERS),
    "primaryCapitalUsd": "1000",
    "historyWeeks": 1,
    "priorDays": PRIOR_DAYS,
    "entry": "skip_subminimum_increases",
    "tieBreak": "eligible_rank",
    "cost": "execution_plus_net_funding_debit",
    "primary": "shrunk_minus_cost",
    "rejection": "two_successive_nonpositive_weeks",
}


class TierSlot(Slot):
    """Apply a USD entry floor to a normalized slot. Reductions are unrestricted."""

    def __init__(
        self,
        source_equity: Decimal,
        cost: Decimal,
        *,
        start: int,
        budget: Decimal,
        minimum: Decimal,
    ):
        super().__init__(source_equity, cost)
        self.start = start
        self.budget = budget
        self.minimum = minimum
        self.skipped = 0
        self.entry_days: set[int] = set()
        self.day = 0
        self.exposure: dict[str, dict[str, Decimal]] = {
            k: defaultdict(Decimal) for k in ("market", "direction", "utcHour")
        }

    def execution_target(self, target: dict[str, Decimal]) -> dict[str, Decimal]:
        for coin, qty in list(target.items()):
            held = self.held.get(coin, ZERO)
            retained = held if held * qty > 0 else ZERO
            increase = abs(qty) - abs(retained)
            if increase <= 0:
                continue
            if increase * self.marks[coin] * self.budget < self.minimum:
                self.skipped += 1
                if retained:
                    target[coin] = retained
                else:
                    del target[coin]
            else:
                self.entry_days.add(self.day)
        return target

    def attribute(self, previous: int, end: int) -> None:
        # Integrate the last known gross exposure until the next receipt.
        while previous < end and self.held:
            hour = previous // HOUR
            until = min(end, (hour + 1) * HOUR)
            for coin, qty in self.held.items():
                weight = abs(qty) * self.marks[coin] * (until - previous)
                self.exposure["market"][coin] += weight
                self.exposure["direction"]["long" if qty > 0 else "short"] += weight
                self.exposure["utcHour"][str(hour % 24)] += weight
            previous = until

    def advance(self, batch: Row, previous: int, interval: int) -> None:
        self.attribute(previous, batch["observed"])
        self.day = (batch["observed"] - self.start) // (24 * HOUR)
        super().advance(batch, previous, interval)

    def finish(self, end: int, prior: int) -> Row:
        self.attribute(prior, end)
        return {
            **super().finish(end, prior),
            "entryDays": len(self.entry_days),
            "skippedIncreases": self.skipped,
            "exposure": self.exposure,
        }


def factories(study: Row, minimum: Decimal) -> dict[str, Factory]:
    return {
        tier: partial(TierSlot, start=study["start"], budget=Decimal(tier) / SLOTS, minimum=minimum)
        for tier in TIERS
    }


def freeze(study: Row, prior: Row, batches: Iterable[Row], minimum: Decimal, families: Row) -> Row:
    ranked = study["ranking"]["ranked"]
    history, books = prior_books(study, prior, batches, ranked, factories(prior, minimum))
    samples = {}
    for tier, (_, details) in books.items():
        samples[tier] = {
            w: {
                k: v
                for k, v in details.get(w, {"issues": ["outside_prior_pool"]}).items()
                if k
                in {
                    "issues",
                    "return",
                    "entryDays",
                    "traded",
                    "funding",
                    "cost",
                    "skippedIncreases",
                }
            }
            for w in ranked
        }
    return selection(study, {**history, "samples": samples}, minimum, families)


def screen(study: Row, samples: Row) -> Row:
    ranked = study["ranking"]["ranked"]
    if set(samples) != set(ranked):
        raise ValueError("Incomplete history universe")
    scores: Row = {}
    excluded = {}
    for w in ranked:
        row = samples[w]
        reasons = eligibility(study, w) or row["issues"]
        if reasons or not row["entryDays"]:
            excluded[w] = reasons or ["no_copied_entry"]
            continue
        days = row["entryDays"]
        if not isinstance(days, int) or not 1 <= days <= 7:
            raise ValueError("Invalid entry day count")
        scores[w] = {
            "net": number(row["return"]),
            "cost": number(row["cost"]) + max(ZERO, -number(row["funding"])),
            "weight": Decimal(days) / (days + PRIOR_DAYS),
        }
    center = None
    if scores:
        center = sum((s["net"] for s in scores.values()), ZERO) / len(scores)
        for score in scores.values():
            score["shrunk"] = center + score["weight"] * (score["net"] - center)
    # Stable ties preserve the actual historical score ordering.
    picks: Row = {"score": study["selected"], "cost": None, "shrunk": None}
    if len(scores) >= SLOTS:
        picks["cost"] = sorted(scores, key=lambda w: scores[w]["cost"])[:SLOTS]
        picks["shrunk"] = sorted(scores, key=lambda w: -scores[w]["shrunk"])[:SLOTS]
    return {
        "selected": picks,
        "groupMean": center,
        "scores": scores,
        "excluded": excluded,
        "excludedShare": Decimal(len(excluded)) / len(ranked),
    }


def selection(study: Row, history: Row, minimum: Decimal, families: Row) -> Row:
    if not minimum.is_finite() or minimum < 0:
        raise ValueError("Invalid minimum order")
    if (
        history["end"] - history["start"] != WEEK
        or not history["end"] <= history["observed"] < cutoff(study)
        or cutoff(study) - history["end"] > 24 * HOUR
        or history["conditions"] != conditions(study)
        or set(history["samples"]) != set(TIERS)
    ):
        raise ValueError("Invalid history for Study E")
    if not isinstance(families, dict) or any(
        not isinstance(label, str) or not label.strip() or label == "unknown"
        for label in families.values()
    ):
        raise ValueError("Supply a wallet to family label mapping")
    tiers = {t: screen(study, history["samples"][t]) for t in TIERS}
    return json.loads(
        canonical(
            {
                "rules": RULES,
                "minimumUsd": minimum,
                "families": families,
                "history": history,
                "tiers": tiers,
            }
        )
    )


def validate_plan(study: Row) -> Row:
    validate(study)
    plan = study.get("selection")
    if not plan or plan != selection(
        study, plan["history"], number(plan["minimumUsd"]), plan["families"]
    ):
        raise ValueError("Missing or inconsistent frozen Study E plan")
    return plan
