"""Study D. Freeze exposure groups from one prior marked week before opening a new tape."""

import json
from collections.abc import Iterable, Iterator
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from itertools import combinations

from app.services.decision_history import canonical, digest
from app.services.decision_study import millis, number
from app.services.ranking_study import (
    HOUR,
    ONE,
    SLOTS,
    WEEK,
    ZERO,
    Row,
    Slot,
    Unavailable,
    replay_paths,
    validate,
)

CAP = Decimal("0.25")
MIN_HOURS = 48
SHRINK_HOURS = 24
THRESHOLD = Decimal("0.60")
SHOCK = Decimal("0.10")
SHARE = ONE / SLOTS
RULES = {
    "version": "diversification-v1",
    "primary": "capped_minus_equal_worst_week",
    "clusterCap": str(CAP),
    "minimumJointHours": MIN_HOURS,
    "shrinkHours": SHRINK_HOURS,
    "threshold": str(THRESHOLD),
    "commonShock": str(SHOCK),
    "historyWeeks": 1,
    "selection": "frozen_top_ten",
    "unallocated": "cash",
}


def conditions(study: Row) -> Row:
    return {
        k: v for k, v in study["ranking"].items() if k not in {"draws", "ranked", "seed", "primary"}
    }


class SourceHistory:
    """Mark known source inventory between receipts, ignoring pre-existing holdings."""

    def __init__(self, start: int, interval: int):
        self.start = start
        self.interval = interval
        self.held: dict[str, Decimal] = {}
        self.marks: dict[str, Decimal] = {}
        self.hour = -1
        self.pnl = ZERO
        self.weights: dict[str, Decimal] = {}
        self.samples: dict[str, Row] = {}

    def record(self, slot: Slot, batch: Row, previous: int) -> None:
        at = batch["observed"]
        current = {c: q for c, q in slot.source.items() if q and c not in slot.carried}
        prices = {}
        for coin in sorted(self.held.keys() | current.keys()):
            quote = batch["marks"].get(coin)
            if (
                not quote
                or not previous < quote["at"] <= quote["received"] <= at
                or at - quote["at"] > self.interval
                or number(quote["mark"]) <= ZERO
            ):
                raise Unavailable("missing_source_mark")
            prices[coin] = number(quote["mark"])
            if coin in self.held:
                self.pnl += self.held[coin] * (prices[coin] - self.marks[coin])
        hour = (at - self.start) // HOUR
        if hour != self.hour:
            if self.weights and hour == self.hour + 1:
                self.samples[str(self.hour)] = {
                    "return": str(self.pnl / slot.capital),
                    "exposure": {k: str(v) for k, v in self.weights.items()},
                }
            amounts = {c: current[c] * prices[c] for c in sorted(current)}
            gross = sum((abs(x) for x in amounts.values()), ZERO)
            self.weights = {c: v / gross for c, v in amounts.items()} if not slot.carried else {}
            self.hour = hour
            self.pnl = ZERO
        self.held, self.marks = current, prices


def cutoff(study: Row) -> int:
    return millis(datetime.fromisoformat(study["effective"]))


def history(study: Row, prior: Row, batches: Iterable[Row]) -> Row:
    validate(study)
    validate(prior)
    if conditions(study) != conditions(prior):
        raise ValueError("Historical network, policy, costs or cadence differ")
    before = cutoff(study)
    if not 0 < before - prior["end"] <= 24 * HOUR:
        raise ValueError("Use the preceding complete week ending before selection")
    sources = study["selected"]
    traces = {w: SourceHistory(prior["start"], prior["intervalMs"]) for w in sources}
    observed = 0
    closed = False

    def checked() -> Iterator[Row]:
        nonlocal observed, closed
        for batch in batches:
            if batch["observed"] >= before:
                raise ValueError("Historical evidence arrived after the selection cutoff")
            observed = max(observed, batch["observed"])
            closed |= batch["through"] == prior["end"] and batch["observed"] >= prior["end"]
            yield batch

    def record(wallet: str, slot: Slot, batch: Row, previous: int) -> None:
        traces[wallet].record(slot, batch, previous)

    _, details, fingerprint = replay_paths(
        prior,
        checked(),
        addresses=[w for w in sources if w in prior["frame"]["eligible"]],
        on_sample=record,
    )
    if not closed:
        raise ValueError("Historical week has no end record")
    issues = {}
    samples = {}
    for w in sources:
        detail = details.get(w, {"issues": ["outside_prior_pool"]})
        reasons = detail["issues"] or (["depleted"] if detail.get("depleted") else [])
        if reasons:
            issues[w] = reasons
        samples[w] = {} if reasons else traces[w].samples
    return {
        "manifest": digest(prior),
        "observations": fingerprint,
        "conditions": conditions(prior),
        "start": prior["start"],
        "end": prior["end"],
        "observed": observed,
        "samples": samples,
        "issues": issues,
    }


def correlation(x: list[Decimal], y: list[Decimal]) -> Decimal | None:
    a = sum(x, ZERO) / len(x)
    b = sum(y, ZERO) / len(y)
    var = sum(((v - a) ** 2 for v in x), ZERO) * sum(((v - b) ** 2 for v in y), ZERO)
    if not var:
        return None
    cov = sum(((v - a) * (w - b) for v, w in zip(x, y, strict=True)), ZERO)
    return max(-ONE, min(ONE, cov / var.sqrt()))


def compare_pair(left: Row, right: Row) -> Row:
    times = sorted(left.keys() & right.keys(), key=int)
    n = len(times)
    same = opposite = ZERO
    shared_hours = same_hours = opposite_hours = 0
    same_markets: dict[str, int] = {}
    opposite_markets: dict[str, int] = {}
    x, y = [], []
    for t in times:
        a, b = left[t]["exposure"], right[t]["exposure"]
        x.append(number(left[t]["return"]))
        y.append(number(right[t]["return"]))
        aligned = hedged = False
        for coin in sorted(a.keys() & b.keys()):
            u, v = number(a[coin]), number(b[coin])
            shared = min(abs(u), abs(v))
            if u * v > 0:
                same += shared
                aligned = True
                same_markets[coin] = same_markets.get(coin, 0) + 1
            else:
                opposite += shared
                hedged = True
                opposite_markets[coin] = opposite_markets.get(coin, 0) + 1
        shared_hours += int(aligned or hedged)
        same_hours += int(aligned)
        opposite_hours += int(hedged)
    raw = correlation(x, y) if n >= MIN_HOURS else None
    shrunk = raw * n / (n + SHRINK_HOURS) if raw is not None else None
    signed = (same - opposite) / n if n else None
    return {
        "jointHours": n,
        "sharedMarketHours": shared_hours,
        "sameSideHours": same_hours,
        "oppositeSideHours": opposite_hours,
        "sameSideHoursByMarket": same_markets,
        "oppositeSideHoursByMarket": opposite_markets,
        "correlation": raw,
        "shrunkCorrelation": shrunk,
        "marketOverlap": (same + opposite) / n if n else None,
        "sameSide": same / n if n else None,
        "oppositeSide": opposite / n if n else None,
        "signedOverlap": signed,
        "linked": n >= MIN_HOURS
        and (
            (shrunk is not None and shrunk >= THRESHOLD)
            or (signed is not None and signed >= THRESHOLD)
        ),
    }


def common_loss(samples: Row, weights: dict[str, Decimal]) -> Decimal:
    """Move all markets together. Missing or sparse books take the adverse side."""
    hours = set().union(*(s.keys() for s in samples.values()))
    if not hours:
        return SHOCK * sum(weights.values(), ZERO)
    worst = ZERO
    for hour in hours:
        net = unknown = ZERO
        for wallet, weight in weights.items():
            path = samples[wallet]
            if len(path) < MIN_HOURS or hour not in path:
                unknown += weight
                continue
            exposure = path[hour]["exposure"]
            net += weight * sum((number(exposure[c]) for c in sorted(exposure)), ZERO)
        worst = max(worst, abs(net) + unknown)
    return SHOCK * worst


def allocation(study: Row, evidence: Row) -> Row:
    """Connected groups share one cap. Unused weight stays in cash."""
    selected = study["selected"]
    samples = evidence["samples"]
    if (
        set(samples) != set(selected)
        or evidence["end"] - evidence["start"] != WEEK
        or not evidence["end"] <= evidence["observed"] < cutoff(study)
        or cutoff(study) - evidence["end"] > 24 * HOUR
        or evidence["conditions"] != conditions(study)
    ):
        raise ValueError("Invalid history for this selection")
    groups = {w: {w} for w in selected}
    pairs = []
    sparse: set[str] = set()
    for a, b in combinations(selected, 2):
        metrics = compare_pair(samples[a], samples[b])
        pairs.append({"left": a, "right": b, **metrics})
        if metrics["jointHours"] < MIN_HOURS:
            sparse.update((a, b))
        if metrics["linked"]:
            merged = groups[a] | groups[b]
            for w in merged:
                groups[w] = merged
    clusters = []
    weights = {}
    for w in selected:
        if w in weights:
            continue
        members = [key for key in selected if key in groups[w]]
        total = min(CAP, SHARE * len(members))
        per_member = (total / len(members)).quantize(Decimal("1e-12"), rounding=ROUND_DOWN)
        weights.update(dict.fromkeys(members, per_member))
        clusters.append(
            {
                "members": members,
                "equalWeight": SHARE * len(members),
                "weight": per_member * len(members),
            }
        )
    invested = sum(weights.values(), ZERO)
    return json.loads(
        canonical(
            {
                "rules": RULES,
                "history": evidence,
                "pairs": pairs,
                "clusters": clusters,
                "weights": weights,
                "cash": ONE - invested,
                "sparsePairs": sum(p["jointHours"] < MIN_HOURS for p in pairs),
                "stress": {
                    "affectedBySparsePairs": sorted(sparse),
                    "equalLoss": common_loss(samples, dict.fromkeys(selected, SHARE)),
                    "cappedLoss": common_loss(samples, weights),
                    "equalAllAdverse": SHOCK,
                    "cappedAllAdverse": SHOCK * invested,
                    "equalSparseLoss": SHOCK * len(sparse) * SHARE,
                    "cappedSparseLoss": SHOCK * sum((weights[w] for w in sorted(sparse)), ZERO),
                },
            }
        )
    )


def validate_plan(study: Row) -> Row:
    validate(study)
    plan = study.get("diversification")
    if not plan or plan != allocation(study, plan["history"]):
        raise ValueError("Missing or inconsistent frozen Study D plan")
    return plan
