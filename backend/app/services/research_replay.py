"""Replay a single forward block under matched execution stresses."""

from collections import deque
from collections.abc import Callable, Iterator
from decimal import Decimal
from functools import partial
from math import ceil

from app.services import diversification_study, research_diagnostics, selection_study
from app.services.decision_study import number
from app.services.ranking_study import ONE, SLOTS, ZERO, Row, replay_books, validate
from app.services.research_review import SCENARIOS
from app.services.selection_study import TierSlot


class StressSlot(TierSlot):
    def __init__(
        self,
        capital: Decimal,
        cost: Decimal,
        *,
        header: Row,
        scenario: str,
        delay: int,
        minimum: Decimal,
    ):
        if scenario == "doubleSlippage":
            cost += number(header["ranking"]["slippageBps"]) / 10000
        super().__init__(
            capital, cost, start=header["start"], budget=Decimal(1000) / SLOTS, minimum=minimum
        )
        self.scenario = scenario
        self.delay = delay
        self.queue: deque[tuple[int, dict[str, Decimal]]] = deque()
        self.step = 0

    def execution_target(self, target: dict[str, Decimal]) -> dict[str, Decimal]:
        target = super().execution_target(target)
        if self.scenario == "liquidity" and self.step % 5 == 0:
            # One common unavailable entry window in five. Preserve reductions.
            for coin, qty in list(target.items()):
                old = self.held.get(coin, ZERO)
                if old * qty <= 0:
                    del target[coin]
                elif abs(qty) > abs(old):
                    target[coin] = old
        return target

    def advance(self, batch: Row, previous: int, interval: int) -> None:
        self.step += 1
        if self.scenario == "delay":
            if self.pending is not None:
                self.queue.append((previous + self.delay, self.pending))
            self.pending = None
            while self.queue and self.queue[0][0] <= previous:
                _, self.pending = self.queue.popleft()
        super().advance(batch, previous, interval)

    def finish(self, end: int, prior: int) -> Row:
        return {**super().finish(end, prior), "closed": self.closed_lifecycles}


def weights(header: Row) -> tuple[dict[str, Decimal], dict[str, Decimal], Decimal]:
    validate(header)
    equal = dict.fromkeys(header["selected"], ONE / SLOTS)
    if "diversification" in header:
        plan = diversification_study.validate_plan(header)
        if all(p["jointHours"] < diversification_study.MIN_HOURS for p in plan["pairs"]):
            raise ValueError("Insufficient diversification evidence")
        return (
            {w: number(v) for w, v in plan["weights"].items()},
            equal,
            Decimal(len(plan["history"]["issues"])) / SLOTS,
        )
    if "selection" in header:
        plan = selection_study.validate_plan(header)
        screen = plan["tiers"]["1000"]
        picks = screen["selected"]
        if not picks["shrunk"] or not picks["cost"]:
            raise ValueError("Too few covered selection candidates")
        return (
            dict.fromkeys(picks["shrunk"], ONE / SLOTS),
            dict.fromkeys(picks["cost"], ONE / SLOTS),
            number(screen["excludedShare"]),
        )
    return equal, dict.fromkeys(header["ranking"]["ranked"][SLOTS : 2 * SLOTS], ONE / SLOTS), ZERO


def path_stats(paths: Row, allocation: dict[str, Decimal]) -> Row:
    peak = low = drawdown = last = ZERO
    variance = ZERO
    for sample in zip(*(paths[w] for w in allocation), strict=True):
        pnl = sum(
            ((v - ONE) * weight for v, weight in zip(sample, allocation.values(), strict=True)),
            ZERO,
        )
        peak = max(peak, pnl)
        low = min(low, pnl)
        drawdown = max(drawdown, peak - pnl)
        variance += (pnl - last) ** 2
        last = pnl
    return {
        "candidate": last,
        "low": low,
        "high": peak,
        "drawdown": drawdown,
        "variance": variance,
        "parts": {w: (paths[w][-1] - ONE) * weight for w, weight in allocation.items()},
    }


def evaluate(header: Row, read: Callable[[], Iterator[Row]], history: list[Row]) -> Row:
    candidate, control, excluded = weights(header)
    wallets = sorted(candidate.keys() | control.keys())
    delays = []
    seen: set[tuple[str, str]] = set()
    first = previous = ZERO
    variance = ZERO
    for row in read():
        if row["observed"] >= header["end"]:
            continue
        mark = row["marks"].get("BTC")
        if (
            not mark
            or not row["observed"] - header["intervalMs"]
            <= mark["at"]
            <= mark["received"]
            <= row["observed"]
        ):
            raise ValueError("Missing or stale BTC benchmark")
        price = number(mark["mark"])
        if price <= 0:
            raise ValueError("Invalid benchmark")
        first = first or price
        if previous:
            variance += ((price - previous) / first) ** 2
        previous = price
        for wallet in wallets:
            for event in row["wallets"].get(wallet, {}).get("fills", []):
                fill_key = (wallet, event["id"])
                if fill_key not in seen:
                    seen.add(fill_key)
                    delays.append(row["observed"] - event["time"])
    if not first:
        raise ValueError("Missing weekly observations")
    # Stress only. Signals and baseline execution never see this future statistic.
    p95 = sorted(delays)[ceil(len(delays) * 0.95) - 1] if delays else header["intervalMs"]
    minimum = number(header["selection"]["minimumUsd"]) if "selection" in header else ZERO
    books, fingerprint = replay_books(
        header,
        read(),
        wallets,
        {
            key: partial(
                StressSlot, header=header, scenario=key, delay=max(1, p95), minimum=minimum
            )
            for key in SCENARIOS
        },
    )
    stress = {}
    parts = control_parts = {}
    for key, (paths, details) in books.items():
        if any(d["issues"] for d in details.values()) or not all(paths):
            raise ValueError("Incomplete forward or stress evidence")
        series = dict(zip(wallets, paths, strict=True))
        a, b = path_stats(series, candidate), path_stats(series, control)
        contributed = a.pop("parts")
        if key == "base":
            parts, control_parts = contributed, b["parts"]
        stress[key] = {**a, "control": b["candidate"]}
    base = stress["base"]
    cost = sum((number(header["ranking"][k]) for k in ("feeBps", "slippageBps")), ZERO) / 10000
    market_return = previous / first - ONE
    past = sum((number(r["marketVariance"]) for r in history), ZERO)
    strategy = sum((number(r["variance"]) for r in history), ZERO)
    match = min(ONE, (strategy / past).sqrt()) if past and strategy else None
    return {
        "start": header["start"],
        "end": header["end"],
        "observations": fingerprint,
        "diagnostics": research_diagnostics.weekly(header, read(), fingerprint),
        "candidate": base["candidate"],
        "control": base["control"],
        "stress": stress,
        "contributions": parts,
        "controlContributions": control_parts,
        "closed": sum(books["base"][1][w]["closed"] for w in candidate),
        "excluded": excluded,
        "p95ReceiptMs": p95 if delays else None,
        "variance": base["variance"],
        "marketVariance": variance,
        "passiveWeight": match,
        "passive": match * (market_return - cost * (2 + market_return))
        if match is not None
        else None,
        "regime": "up"
        if market_return > Decimal("0.01")
        else "down"
        if market_return < Decimal("-0.01")
        else "flat",
    }
