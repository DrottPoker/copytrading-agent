"""Study A. Compare rank bands with seeded portfolios on one delayed, marked tape."""

import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.services.decision_history import canonical, digest
from app.services.decision_study import millis, number
from app.services.source_fill_ordering import source_fill_order_key

type Row = dict[str, Any]
SLOTS = 10
DRAWS = 1000
HOUR = 3_600_000
WEEK = 168 * HOUR
ZERO = Decimal(0)
ONE = Decimal(1)
VERSION = "ranking-v1"


def protocol(study: Row, *, fee_bps: Decimal, slippage_bps: Decimal) -> Row:
    """Freeze the actual draws. Eligibility, including tie order, comes from the frame."""
    eligible = study["frame"]["eligible"]
    ranked = sorted(eligible, key=lambda a: eligible[a]["eligibleRank"])
    if len(ranked) < 2 * SLOTS:
        raise ValueError("Study A needs at least 20 eligible wallets")
    if [eligible[a]["eligibleRank"] for a in ranked] != list(range(1, len(ranked) + 1)):
        raise ValueError("Incomplete eligible ranking")
    if study["selected"] != ranked[:SLOTS] or study["controls"] != sorted(ranked[SLOTS:]):
        raise ValueError("A full frozen universe is required")
    if study["end"] - study["start"] != WEEK or not 60_000 <= study["intervalMs"] <= 900_000:
        raise ValueError("Use seven days and an interval between 60 and 900 seconds")
    if not ZERO <= fee_bps < 10000 or not ZERO <= slippage_bps < 10000:
        raise ValueError("Invalid execution cost")
    # Sampling indices keeps all 1,000 draws compact and independent of address spelling.
    rng = random.Random(f"{VERSION}:{study['seed']}:{study['start']}")
    return {
        "version": VERSION,
        "network": study["frame"]["network"],
        "policy": study["frame"]["policy"],
        "engine": study["frame"]["engine"],
        "ranked": ranked,
        "slots": SLOTS,
        "seed": study["seed"],
        "intervalMs": study["intervalMs"],
        "feeBps": str(fee_bps),
        "slippageBps": str(slippage_bps),
        "execution": "next_batch_mark",
        "turnover": "weekly_flat_start",
        "terminalValuation": "last_mark_less_exit_cost",
        "slotGrossTarget": "1",
        "primary": "top10_minus_ranks11to20",
        "draws": [sorted(rng.sample(range(len(ranked)), SLOTS)) for _ in range(DRAWS)],
    }


def validate(study: Row) -> None:
    rules = study.get("ranking")
    if not rules or rules != protocol(
        study, fee_bps=number(rules["feeBps"]), slippage_bps=number(rules["slippageBps"])
    ):
        raise ValueError("Missing or inconsistent Study A protocol")
    if (
        not millis(datetime.fromisoformat(study["effective"]))
        <= millis(datetime.fromisoformat(study["observed"]))
        < study["start"]
    ):
        raise ValueError("Selection was not available at enrollment")


def eligibility(study: Row, address: str) -> list[str]:
    member = study["members"].get(address)
    row = study["frame"]["eligible"][address]
    run = study["runs"].get(row["run"])
    if not member or not run:
        return ["missing_score_run"]
    issues = set(member["issues"])
    if datetime.fromisoformat(run["completed"]) >= datetime.fromisoformat(study["effective"]):
        issues.add("late_score")
    if run["inputs"]["engine"] != study["frame"]["engine"]:
        issues.add("engine_changed")
    if run["policy"] != study["frame"]["policy"]:
        issues.add("policy_changed")
    meta = member["inputs"].get("wallet") or {}
    if meta.get("synced_revision") is None or meta["synced_revision"] != meta.get("fill_revision"):
        issues.add("incomplete_import")
    if capital(member) <= 0:
        issues.add("missing_start_equity")
    return sorted(issues)


def capital(member: Row) -> Decimal:
    features = member["inputs"].get("features") or {}
    return number(features.get("current_account_value_usd") or 0)


class Unavailable(Exception):
    """Censor the original selection. Never promote another rank."""


def ordered(event: Row) -> tuple[Any, ...]:
    return source_fill_order_key(
        {
            "timestampMs": event["time"],
            "coin": event["coin"],
            "externalFillId": event["id"],
            "rawJson": event,
        }
    )


class Slot:
    """One unit of starting equity. No shared capital or actual account inventory."""

    def __init__(self, source_equity: Decimal, cost: Decimal):
        self.capital = source_equity
        self.cost = cost
        self.value = ONE
        self.turnover = ZERO
        self.funding = ZERO
        self.held: dict[str, Decimal] = {}
        self.marks: dict[str, Decimal] = {}
        self.oracle: dict[str, Decimal] = {}
        self.source: dict[str, Decimal] = {}
        self.carried: set[str] = set()
        self.seen: dict[str, Row] = {}
        self.pending: dict[str, Decimal] | None = None
        self.last_fill: dict[str, int] = {}
        self.due: dict[tuple[int, str], Decimal] = {}
        self.ignored = 0
        self.closed_lifecycles = 0
        self.values = [ONE]

    def signals(self, record: Row, batch: Row) -> None:
        if record["issues"]:
            raise Unavailable(",".join(sorted(record["issues"])))
        changed = False
        for event in sorted(record["fills"], key=ordered):
            if not batch["since"] <= event["time"] < batch["through"]:
                raise Unavailable("invalid_exchange_time")
            if event["id"] in self.seen:
                if self.seen[event["id"]] != event:
                    raise Unavailable("conflicting_fill")
                continue
            self.seen[event["id"]] = event
            coin = event["coin"]
            before = number(event["startPosition"])
            qty = number(event["size"])
            if event["side"] not in ("A", "B") or qty <= 0:
                raise Unavailable("invalid_fill")
            if (
                event["time"] < self.last_fill.get(coin, 0)
                or self.source.get(coin, before) != before
            ):
                raise Unavailable("position_gap")
            if coin not in self.source and before:
                self.carried.add(coin)
            self.last_fill[coin] = event["time"]
            after = before + (qty if event["side"] == "B" else -qty)
            if not {
                "Open Long": after > before >= 0,
                "Open Short": after < before <= 0,
                "Close Long": 0 <= after < before,
                "Close Short": 0 >= after > before,
                "Long > Short": before > 0 > after,
                "Short > Long": before < 0 < after,
            }.get(event["dir"], False):
                raise Unavailable("invalid_direction")
            self.source[coin] = after
            if coin in self.carried:
                self.ignored += 1
                if before * after > 0:
                    continue
                self.carried.remove(coin)
            elif before and before * after <= 0:
                self.closed_lifecycles += 1
            changed = True
        if changed:
            self.pending = {
                c: q / self.capital for c, q in self.source.items() if q and c not in self.carried
            }

    def settle(self, batch: Row, previous: int) -> None:
        # Accrue the inventory held before the boundary. Publish only observed rates.
        at = batch["observed"]
        for hour in range((previous // HOUR + 1) * HOUR, at + 1, HOUR):
            for coin, qty in self.held.items():
                if coin not in self.oracle:
                    raise Unavailable("missing_oracle")
                self.due[hour, coin] = qty * self.oracle[coin]
        for (hour, coin), exposure in list(self.due.items()):
            rate = batch.get("rates", {}).get(str(hour), {}).get(coin)
            if rate is None:
                continue
            paid = exposure * number(rate)
            self.funding -= paid
            self.value -= paid
            del self.due[hour, coin]

    def execution_target(self, target: dict[str, Decimal]) -> dict[str, Decimal]:
        return target

    def advance(self, batch: Row, previous: int, interval: int) -> None:
        self.settle(batch, previous)
        prices = {}
        for coin in sorted(self.held.keys() | (self.pending or {}).keys()):
            q = batch["marks"].get(coin)
            if (
                not q
                or not previous < q["at"] <= q["received"] <= batch["observed"]
                or batch["observed"] - q["at"] > interval
            ):
                raise Unavailable("missing_or_stale_mark")
            price = number(q["mark"])
            if price <= 0:
                raise Unavailable("invalid_mark")
            prices[coin] = price
            if coin in self.held:
                self.value += self.held[coin] * (price - self.marks[coin])
            oracle = number(q.get("oracle") or 0)
            if oracle > 0:
                self.oracle[coin] = oracle
            else:
                self.oracle.pop(coin, None)
        self.marks = prices
        if self.pending is not None:
            gross = sum((abs(q) * prices[c] for c, q in self.pending.items()), ZERO)
            scale = min(ONE, max(ZERO, self.value) / gross) if gross else ONE
            target = self.execution_target({c: q * scale for c, q in self.pending.items()})
            traded = sum(
                (abs(target.get(c, ZERO) - self.held.get(c, ZERO)) * prices[c] for c in prices),
                ZERO,
            )
            self.value -= traded * self.cost
            self.turnover += traded
            self.held = target
            self.pending = None
        if self.value <= 0:
            if self.due:
                raise Unavailable("missing_funding")
            # Each independent slot can lose its own starting capital only.
            self.turnover += sum((abs(q) * prices[c] for c, q in self.held.items()), ZERO)
            self.held.clear()
            self.value = ZERO
        self.values.append(self.value)

    def finish(self, end: int, prior: int) -> Row:
        if self.due or (self.held and (end - 1) // HOUR > prior // HOUR):
            raise Unavailable("missing_funding")
        exit_notional = sum((abs(q) * self.marks[c] for c, q in self.held.items()), ZERO)
        self.turnover += exit_notional
        self.value -= exit_notional * self.cost
        self.value = max(self.value, ZERO)
        self.values[-1] = self.value
        return {
            "issues": [],
            "return": self.value - ONE,
            "depleted": self.value == ZERO,
            "traded": self.turnover,
            "terminalNotional": exit_notional,
            "cost": self.turnover * self.cost,
            "funding": self.funding,
            "sourceFills": len(self.seen),
            "ignoredCarriedFills": self.ignored,
            "unexecutedLastSignal": self.pending is not None,
        }


def portfolio(paths: list[list[Decimal]], indices: list[int]) -> Row | None:
    series = [paths[i] for i in indices]
    if not all(series):
        return None
    peak = ONE
    drawdown = ZERO
    value = ONE
    for sample in zip(*series, strict=True):
        value = sum(sample, ZERO) / SLOTS
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value / peak)
    return {"return": value - ONE, "maxDrawdown": drawdown}


def difference(first: Row, second: Row) -> Row:
    return {
        "return": first["return"] - second["return"],
        "drawdownReduction": second["maxDrawdown"] - first["maxDrawdown"],
    }


def mean(rows: list[Row]) -> Row | None:
    if not rows:
        return None
    return {k: sum((row[k] for row in rows), ZERO) / len(rows) for k in rows[0]}


type Factory = Callable[[Decimal, Decimal], Slot]
type Book = tuple[list[list[Decimal]], Row]
type Sample = Callable[[str, Slot, Row, int], None]


def replay_paths(
    study: Row,
    batches: Iterable[Row],
    *,
    addresses: list[str] | None = None,
    on_sample: Sample | None = None,
) -> tuple[list[list[Decimal]], Row, str]:
    ranked = study["ranking"]["ranked"] if addresses is None else addresses
    books, fingerprint = replay_books(study, batches, ranked, {"base": Slot}, on_sample)
    paths, details = books["base"]
    return paths, details, fingerprint


def replay_books(
    study: Row,
    batches: Iterable[Row],
    ranked: list[str],
    factories: dict[str, Factory],
    on_sample: Sample | None = None,
) -> tuple[dict[str, Book], str]:
    """Stream one week once, keeping independent marked equity for each sizing rule."""
    rules = study["ranking"]
    cost = (number(rules["feeBps"]) + number(rules["slippageBps"])) / 10000
    details: dict[str, Row] = {key: {} for key in factories}
    slots = {}
    for address in ranked:
        issues = eligibility(study, address)
        for key, factory in factories.items():
            if issues:
                details[key][address] = {"issues": issues}
            else:
                slots[key, address] = factory(capital(study["members"][address]), cost)

    prior = through = study["start"]
    interval = study["intervalMs"]
    fingerprint = hashlib.sha256()
    complete = False
    issue = None
    for batch in batches:
        at = batch["observed"]
        if at >= study["end"]:
            complete |= batch["through"] == study["end"]
            continue
        fingerprint.update(canonical(batch).encode() + b"\n")
        if issue:
            continue
        if complete or not (
            study["start"] <= batch["since"] <= through < batch["through"] <= at and prior < at
        ):
            issue = "invalid_clock_or_gap"
            continue
        if at - prior > 2 * interval or at - batch["through"] > interval:
            issue = "observation_gap"
            continue
        for (key, address), slot in list(slots.items()):
            if slot.value == ZERO:
                slot.values.append(ZERO)
                continue
            record = batch["wallets"].get(address)
            try:
                if record is None:
                    raise Unavailable("missing_wallet")
                slot.advance(batch, prior, interval)
                # A signal learned here can trade only on a later observation.
                if slot.value > ZERO:
                    slot.signals(record, batch)
                    if on_sample is not None:
                        on_sample(address, slot, batch, prior)
            except Unavailable as exc:
                details[key][address] = {"issues": str(exc).split(",")}
                del slots[key, address]
        prior, through = at, batch["through"]

    if not issue and (not complete or study["end"] - through > 2 * interval):
        issue = "incomplete_week"
    if issue:
        slots.clear()
        for key in factories:
            details[key] = {address: {"issues": [issue]} for address in ranked}
    for (key, address), slot in list(slots.items()):
        try:
            details[key][address] = slot.finish(study["end"], prior)
        except Unavailable as exc:
            details[key][address] = {"issues": [str(exc)]}
            del slots[key, address]
    books = {}
    for key in factories:
        paths = [slots[key, w].values if (key, w) in slots else [] for w in ranked]
        books[key] = (paths, details[key])
    return books, fingerprint.hexdigest()


def conditions(study: Row) -> Row:
    return {
        k: v for k, v in study["ranking"].items() if k not in {"draws", "ranked", "seed", "primary"}
    }


def cutoff(study: Row) -> int:
    return millis(datetime.fromisoformat(study["effective"]))


def prior_books(
    study: Row,
    prior: Row,
    batches: Iterable[Row],
    sources: list[str],
    factories: dict[str, Factory],
    on_sample: Sample | None = None,
) -> tuple[Row, dict[str, Book]]:
    validate(study)
    validate(prior)
    if conditions(study) != conditions(prior):
        raise ValueError("Historical network, policy, costs or cadence differ")
    before = cutoff(study)
    if not 0 < before - prior["end"] <= 24 * HOUR:
        raise ValueError("Use the preceding complete week ending before selection")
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

    books, fingerprint = replay_books(
        prior,
        checked(),
        [w for w in sources if w in prior["frame"]["eligible"]],
        factories,
        on_sample,
    )
    if not closed:
        raise ValueError("Historical week has no end record")
    return {
        "manifest": digest(prior),
        "observations": fingerprint,
        "conditions": conditions(prior),
        "start": prior["start"],
        "end": prior["end"],
        "observed": observed,
    }, books


def evaluate(study: Row, batches: Iterable[Row]) -> Row:
    validate(study)
    rules = study["ranking"]
    ranked = rules["ranked"]
    paths, wallets, fingerprint = replay_paths(study, batches)
    for address, result in wallets.items():
        meta = study["members"].get(address, {}).get("inputs", {}).get("wallet") or {}
        result["historyWarnings"] = [
            key
            for key in ("unmatched_close_fill_count", "preexisting_open_fill_count")
            if meta.get(key)
        ]
    top = portfolio(paths, list(range(SLOTS)))
    next_ten = portfolio(paths, list(range(SLOTS, 2 * SLOTS)))
    random_results = [portfolio(paths, indices) for indices in rules["draws"]]
    valid = [r for r in random_results if r is not None]
    random_mean = mean(valid) if len(valid) == DRAWS else None
    excluded = sum(1 for p in paths if not p)
    active = {w for w, s in study["frame"]["sources"].items() if s["active"]}
    return {
        "start": study["start"],
        "end": study["end"],
        "manifest": digest(study),
        "observations": fingerprint,
        "topWallets": ranked[:SLOTS],
        "nextWallets": ranked[SLOTS : 2 * SLOTS],
        "topOutsideActive": sorted(set(ranked[:SLOTS]) - active),
        "activeOutsideTop": sorted(active - set(ranked[:SLOTS])),
        "eligible": len(ranked),
        "excluded": excluded,
        "excludedShare": Decimal(excluded) / len(ranked),
        "exclusions": dict(Counter(reason for r in wallets.values() for reason in r["issues"])),
        "top": top,
        "next": next_ten,
        "randomEvaluated": len(valid),
        "randomMean": random_mean,
        "topMinusNext": difference(top, next_ten) if top and next_ten else None,
        "topMinusRandom": difference(top, random_mean) if top and random_mean else None,
        "randomResults": random_results,
        "wallets": wallets,
    }


def report(files: Iterable[tuple[Row, Iterable[Row]]]) -> Row:
    weeks: list[Row] = []
    fixed = None
    for study, batches in files:
        if any(study["start"] < w["end"] and study["end"] > w["start"] for w in weeks):
            raise ValueError("Study weeks overlap")
        if "ranking" not in study:
            raise ValueError("Missing Study A protocol")
        conditions = {k: v for k, v in study["ranking"].items() if k not in {"ranked", "draws"}}
        if fixed is not None and fixed != conditions:
            raise ValueError("Study protocols or policies differ")
        fixed = conditions
        weeks.append(evaluate(study, batches))
    if not weeks:
        raise ValueError("Supply at least one frozen week")
    weeks.sort(key=lambda w: w["start"])
    return json.loads(
        canonical(
            {
                "protocol": fixed,
                "weeks": weeks,
                "comparisons": {
                    key: {
                        "pairedWeeks": sum(w[key] is not None for w in weeks),
                        "mean": mean([w[key] for w in weeks])
                        if all(w[key] is not None for w in weeks)
                        else None,
                    }
                    for key in ("topMinusNext", "topMinusRandom")
                },
            }
        )
    )
