"""Replays a copy strategy day by day on the stored history of every source.

Selection for a day uses only the score snapshots of the day before and the
holding times known when the day began. Money is counted as a share of a fixed
starting balance, split evenly over the source places, so results add up over
days and sources. The replay compares rules; it does not forecast an account.
"""

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import fmean, stdev

from app.services.replay_copies import CopiedPosition, CopyBook
from app.services.replay_history import RANKINGS, ScoreSnapshot

# Smaller accounts make the copy scale, and with it the result, unreliable.
MIN_ACCOUNT_VALUE_USD = 1000.0
# Random portfolios keep their picks this long, so they trade about as rarely as ranked ones.
RANDOM_PICK_DAYS = 7
BOOTSTRAP_SAMPLES = 2000
DAYS_PER_WEEK = 7
# Upper ends in hours of the holding time classes in the report; the last is open.
HOLD_CLASSES = (1 / 60, 1.0, 8.0, 72.0, float("inf"))


@dataclass(frozen=True)
class ReplayRules:
    """A strategy. The defaults follow the live rules with no change."""

    rank: str = "score"
    sources: int = 10
    retain_rank: int = 12
    min_score: float = 50.0
    # Copy only sources that typically hold at least this long; None copies all.
    min_hold_hours: float | None = None
    # Give the place of a source that holds too briefly to the next in rank.
    # The paper experiment cannot do that, because all accounts share the sources.
    replace_quick: bool = False
    # Close a dropped source's copies at the end of this day, counting the day
    # it was dropped as the first; None waits for the source.
    close_dropped_days: int | None = None
    # Fees and slippage per side.
    cost_bps: float = 6.5
    # Largest copy, as a multiple of the source's place in the balance.
    exposure_cap: float = 3.0

    def __post_init__(self) -> None:
        if self.rank not in RANKINGS:
            raise ValueError(f"Unknown ranking {self.rank}.")
        if self.sources < 1 or self.retain_rank < self.sources:
            raise ValueError("The retain rank must be at least the number of sources, 1 or more.")
        if self.close_dropped_days is not None and self.close_dropped_days < 1:
            raise ValueError("Dropped sources close after a whole number of days, 1 or more.")
        if self.cost_bps < 0 or self.exposure_cap <= 0:
            raise ValueError("The cost cannot be negative and the exposure cap must be positive.")


@dataclass(frozen=True, slots=True)
class DaySources:
    """The sources of one day, with the account value their copies scale by."""

    account_values: Mapping[str, float]
    # Selected sources whose entries the holding time rule skips.
    quick: frozenset[str]


Selection = dict[int, DaySources]


@dataclass(frozen=True)
class ReplayResult:
    """One replayed portfolio; money is a share of the starting balance."""

    days: list[float]
    by_source: dict[str, float]
    turnover: float
    cost: float
    average_exposure: float
    copies: int

    @property
    def total(self) -> float:
        return sum(self.days)

    @property
    def halves(self) -> tuple[float, float]:
        middle = len(self.days) // 2
        return sum(self.days[:middle]), sum(self.days[middle:])

    @property
    def max_drawdown(self) -> float:
        """Largest fall from a peak, as a share of the starting balance."""

        total = peak = drawdown = 0.0
        for day in self.days:
            total += day
            peak = max(peak, total)
            drawdown = max(drawdown, peak - total)
        return drawdown

    @property
    def weekly_t(self) -> float | None:
        """Mean week over its standard error; below about 2 it can be chance."""

        weeks = [
            sum(self.days[start : start + DAYS_PER_WEEK])
            for start in range(0, len(self.days) - DAYS_PER_WEEK + 1, DAYS_PER_WEEK)
        ]
        return t_value(weeks)

    def without_best(self, count: int) -> float:
        best = sorted(self.by_source.values(), reverse=True)[:count]
        return self.total - sum(value for value in best if value > 0)

    def source_interval(self, *, seed: int) -> tuple[float, float] | None:
        """95% interval of the total when the copied sources are drawn again."""

        values = list(self.by_source.values())
        if len(values) < 2:
            return None
        draw = random.Random(seed)
        totals = sorted(sum(draw.choices(values, k=len(values))) for _ in range(BOOTSTRAP_SAMPLES))
        return totals[int(BOOTSTRAP_SAMPLES * 0.025)], totals[int(BOOTSTRAP_SAMPLES * 0.975)]


def t_value(values: Sequence[float]) -> float | None:
    """The mean over its standard error; None when the values cannot tell."""

    if len(values) < 2 or (spread := stdev(values)) == 0:
        return None
    return float(fmean(values) / spread * len(values) ** 0.5)


@dataclass(frozen=True)
class HoldClass:
    """What copying every closed position of one holding time earned before costs."""

    up_to_hours: float
    positions: int
    edge_bps: float | None


@dataclass(frozen=True)
class ReplayComparison:
    """The live rules against changed rules, on the same history."""

    first_day: int
    last_day: int
    lag_ms: int
    base_rules: ReplayRules
    rules: ReplayRules
    base: ReplayResult
    changed: ReplayResult
    # Totals of the same random portfolios under both rules, in pairs.
    random_base: list[float] = field(default_factory=list)
    random_changed: list[float] = field(default_factory=list)
    benchmark_return: float | None = None
    hold_classes: list[HoldClass] = field(default_factory=list)

    @property
    def random_better(self) -> float | None:
        """Share of random portfolios the changed rules improve."""

        pairs = list(zip(self.random_base, self.random_changed, strict=True))
        if not pairs:
            return None
        return sum(changed > base for base, changed in pairs) / len(pairs)


def compare_rules(
    book: CopyBook, rules: ReplayRules, *, base_rules: ReplayRules, portfolios: int, seed: int
) -> ReplayComparison:
    openings = positions_by_opening(book)
    first_day, last_day = replay_days(book)

    def replay(replayed: ReplayRules, picks_seed: int | None = None) -> ReplayResult:
        selection = select_sources(book, replayed, picks_seed=picks_seed)
        return replay_portfolio(book, replayed, selection, openings=openings)

    seeds = range(seed, seed + portfolios)
    return ReplayComparison(
        first_day=first_day,
        last_day=last_day,
        lag_ms=book.lag_ms,
        base_rules=base_rules,
        rules=rules,
        base=replay(base_rules),
        changed=replay(rules),
        random_base=[replay(base_rules, number).total for number in seeds],
        random_changed=[replay(rules, number).total for number in seeds],
        benchmark_return=benchmark_return(book),
        hold_classes=hold_classes(book),
    )


def replay_days(book: CopyBook) -> tuple[int, int]:
    """From the day after the first snapshot to the last day with fills."""

    first_day = min(book.snapshots) + 1
    if first_day > book.last_day:
        raise ValueError("The history ends before the first score snapshot can be used.")
    return first_day, book.last_day


def positions_by_opening(book: CopyBook) -> dict[tuple[str, int], list[int]]:
    openings: dict[tuple[str, int], list[int]] = {}
    for number, position in enumerate(book.positions):
        if position.rows:
            openings.setdefault((position.wallet, position.first_day), []).append(number)
    return openings


def select_sources(
    book: CopyBook,
    rules: ReplayRules,
    *,
    picks_seed: int | None = None,
    order: Mapping[int, Mapping[str, float]] | None = None,
    first_day: int | None = None,
) -> Selection:
    """The copied sources of each day, ranked, or random with a seed.

    A random portfolio draws from every wallet with a score, so it tests the
    other rules apart from the ranking. ``order`` gives the wallets to choose
    from by day, with the values that rank them, in place of the scores and
    their minimum. The selection starts empty on ``first_day``.
    """

    replay_first, last_day = replay_days(book)
    first_day = max(first_day, replay_first) if first_day is not None else replay_first
    draw = random.Random(picks_seed) if picks_seed is not None else None
    selection: Selection = {}
    copied: list[str] = []
    values: dict[str, float] = {}
    quick: frozenset[str] = frozenset()

    def holds_long_enough(wallet: str, day: int) -> bool:
        hours = book.hold_hours.get((wallet, day))
        return rules.min_hold_hours is None or (hours is not None and hours >= rules.min_hold_hours)

    for day in range(first_day, last_day + 1):
        # A day without snapshots keeps the sources of the day before.
        if snapshots := book.snapshots.get(day - 1):
            ordered = order.get(day, {}) if order is not None else None
            pool = {
                item.wallet: item
                for item in snapshots
                if item.account_value >= MIN_ACCOUNT_VALUE_USD
                and (item.wallet, day) in book.hold_hours
                and (not rules.replace_quick or holds_long_enough(item.wallet, day))
                and (ordered is None or item.wallet in ordered)
            }
            if draw is not None:
                renew = (day - first_day) % RANDOM_PICK_DAYS == 0
                copied = random_sources(pool, [] if renew else copied, rules.sources, draw)
            else:
                values_by_wallet = (
                    {wallet: ordered[wallet] for wallet in pool}
                    if ordered is not None
                    else ranking_values(pool, rules)
                )
                copied = ranked_sources(values_by_wallet, copied, rules)
            values = {wallet: pool[wallet].account_value for wallet in copied}
            quick = frozenset(wallet for wallet in copied if not holds_long_enough(wallet, day))
        selection[day] = DaySources(account_values=values, quick=quick)
    return selection


def ranking_values(pool: Mapping[str, ScoreSnapshot], rules: ReplayRules) -> dict[str, float]:
    """What ranks the wallets that reach the minimum score."""

    ranking = RANKINGS.index(rules.rank)
    return {
        wallet: item.ranks[ranking]
        for wallet, item in pool.items()
        if item.ranks[0] >= rules.min_score
        and item.ranks[0] > 0
        and item.ranks[ranking] == item.ranks[ranking]
    }


def ranked_sources(
    values: Mapping[str, float], copied: Sequence[str], rules: ReplayRules
) -> list[str]:
    """The live selection: copied sources keep their place up to the retain rank."""

    ranked = sorted(values, key=lambda wallet: (-values[wallet], wallet))
    kept = [wallet for wallet in ranked[: rules.retain_rank] if wallet in copied][: rules.sources]
    newcomers = [wallet for wallet in ranked if wallet not in kept]
    return [*kept, *newcomers[: rules.sources - len(kept)]]


def random_sources(
    pool: Mapping[str, ScoreSnapshot], copied: Sequence[str], count: int, draw: random.Random
) -> list[str]:
    kept = [wallet for wallet in copied if wallet in pool]
    free = sorted(pool.keys() - set(kept))
    return [*kept, *draw.sample(free, min(count - len(kept), len(free)))]


def replay_portfolio(
    book: CopyBook,
    rules: ReplayRules,
    selection: Selection,
    *,
    openings: Mapping[tuple[str, int], Sequence[int]] | None = None,
) -> ReplayResult:
    """Open the copies of each day's sources and carry them to their exits."""

    openings = openings if openings is not None else positions_by_opening(book)
    cost = rules.cost_bps / 10_000
    days: list[float] = []
    by_source: dict[str, float] = {}
    dropped_since: dict[str, int] = {}
    held: list[tuple[CopiedPosition, float]] = []
    turnover = exposure = 0.0
    copies = 0
    for day, sources in sorted(selection.items()):
        for position, _ in held:
            if position.wallet not in sources.account_values:
                dropped_since.setdefault(position.wallet, day)
        for wallet, account_value in sources.account_values.items():
            dropped_since.pop(wallet, None)
            if wallet in sources.quick:
                continue
            for number in openings.get((wallet, day), ()):
                position = book.positions[number]
                largest = position.peak_notional / account_value
                scale = rules.exposure_cap / max(largest, rules.exposure_cap)
                held.append((position, scale / account_value / rules.sources))
                copies += 1
        earned = 0.0
        still_held: list[tuple[CopiedPosition, float]] = []
        for position, scale in held:
            offset = day - position.first_day
            row = position.first_row + offset
            traded = book.turnover[row] * scale
            value = book.exposure[row] * scale
            gross = book.gross[row] * scale
            dropped = dropped_since.get(position.wallet)
            due = (
                rules.close_dropped_days is not None
                and dropped is not None
                and day - dropped + 1 >= rules.close_dropped_days
            )
            if due:
                traded += value
                value = 0.0
            profit = gross - traded * cost
            earned += profit
            turnover += traded
            exposure += value
            by_source[position.wallet] = by_source.get(position.wallet, 0.0) + profit
            if not due and offset + 1 < position.rows:
                still_held.append((position, scale))
        held = still_held
        days.append(earned)
    return ReplayResult(
        days=days,
        by_source=by_source,
        turnover=turnover,
        cost=turnover * cost,
        average_exposure=exposure / len(days) if days else 0.0,
        copies=copies,
    )


def benchmark_return(book: CopyBook, *, first_day: int | None = None) -> float | None:
    """What holding the benchmark coin returned from ``first_day``, or over the replayed days."""

    replay_first, last_day = replay_days(book)
    first_day = first_day if first_day is not None else replay_first
    if not book.benchmark or first_day == book.first_day:
        return None
    start = book.benchmark[first_day - 1 - book.first_day]
    end = book.benchmark[last_day - book.first_day]
    return end / start - 1 if start and end else None


def hold_classes(book: CopyBook) -> list[HoldClass]:
    """Copied profit per traded dollar by holding time, over every closed position."""

    count = [0] * len(HOLD_CLASSES)
    gross = [0.0] * len(HOLD_CLASSES)
    turnover = [0.0] * len(HOLD_CLASSES)
    for position in book.positions:
        if not position.source_closed or position.ended_ms is None:
            continue
        hours = (position.ended_ms - position.opened_ms) / 3_600_000
        index = next(i for i, limit in enumerate(HOLD_CLASSES) if hours < limit)
        rows = slice(position.first_row, position.first_row + position.rows)
        count[index] += 1
        gross[index] += sum(book.gross[rows])
        turnover[index] += sum(book.turnover[rows])
    return [
        HoldClass(
            up_to_hours=limit,
            positions=count[index],
            edge_bps=gross[index] / turnover[index] * 10_000 if turnover[index] > 0 else None,
        )
        for index, limit in enumerate(HOLD_CLASSES)
    ]
