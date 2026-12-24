"""Judges wallet rankings by what copying the wallets earned afterwards.

Both rankings order the same wallets from what was known as the day began. Each
is compared with the later result of every wallet and, as a portfolio, with
random picks from the same wallets. All of it is also read without the market's
own move: when the whole market falls, a ranking that only favors short wallets
looks skilled.
"""

from array import array
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import StrEnum
from statistics import StatisticsError, correlation, fmean

from app.services.replay_copies import BENCHMARK_COIN, CopiedPosition, CopyBook
from app.services.replay_history import DAY_MS, day_date, day_number
from app.services.replay_measures import (
    CANDIDATE_CHOSEN_THROUGH,
    CopyMeasures,
    DayOrder,
    candidate_order,
    measures_at,
    relative_ranks,
    wallet_records,
)
from app.services.strategy_replay import (
    DAYS_PER_WEEK,
    MIN_ACCOUNT_VALUE_USD,
    ReplayRules,
    Selection,
    benchmark_return,
    positions_by_opening,
    replay_days,
    replay_portfolio,
    select_sources,
    t_value,
)

FIRST_TEST_DAY = CANDIDATE_CHOSEN_THROUGH + timedelta(days=1)
# A wallet's later result counts the copies opened this many days ahead.
RESULT_DAYS = 7
# The order of fewer wallets than this says nothing.
MIN_WALLETS = 12
# What the candidate has to show, fixed before any test day was seen. Only days
# with a later result count, and the last six days of a history have none yet.
REQUIRED_DAYS = 50
REQUIRED_T = 2.0
REQUIRED_BEATEN = 0.9


class Verdict(StrEnum):
    SEEN_DAYS = "seen_days"
    TOO_EARLY = "too_early"
    HOLDS = "holds"
    DOES_NOT_HOLD = "does_not_hold"


@dataclass(frozen=True)
class RankingView:
    """How one ranking did."""

    # Days with a later result for enough wallets.
    judged_days: int
    # Rank correlation with the later result, as the mean of the weeks.
    correlation: float | None
    correlation_t: float | None
    # The top sources as a portfolio, and the share of random portfolios below it.
    total: float
    beaten: float


@dataclass(frozen=True)
class MarketView:
    """Both rankings and the random picks, as copied or without the market's move."""

    random_mean: float
    score: RankingView
    candidate: RankingView


@dataclass(frozen=True)
class RankingComparison:
    first_day: int
    last_day: int
    lag_ms: int
    cost_bps: float
    sources: int
    portfolios: int
    # Mean number of wallets ranked a day.
    wallets: float
    benchmark_return: float | None
    as_copied: MarketView
    without_market: MarketView

    @property
    def days(self) -> int:
        return self.last_day - self.first_day + 1

    @property
    def judged_days(self) -> int:
        """Days on which both views could judge the candidate."""

        return min(self.as_copied.candidate.judged_days, self.without_market.candidate.judged_days)

    @property
    def verdict(self) -> Verdict:
        """Whether the candidate has earned a paper experiment."""

        if self.first_day < day_number(FIRST_TEST_DAY):
            return Verdict.SEEN_DAYS
        copied, neutral = self.as_copied.candidate, self.without_market.candidate
        if self.judged_days < REQUIRED_DAYS:
            return Verdict.TOO_EARLY
        holds = (
            (neutral.correlation_t or 0.0) >= REQUIRED_T
            and min(copied.beaten, neutral.beaten) >= REQUIRED_BEATEN
            and copied.total > 0
        )
        return Verdict.HOLDS if holds else Verdict.DOES_NOT_HOLD


def compare_rankings(
    book: CopyBook, rules: ReplayRules, *, first_day: int, portfolios: int, seed: int
) -> RankingComparison:
    """The score against the candidate from ``first_day`` to the end of the history."""

    if portfolios < 1:
        raise ValueError("The rankings need at least one random portfolio to compare with.")
    replay_first, last_day = replay_days(book)
    first_day = max(first_day, replay_first)
    if first_day > last_day:
        raise ValueError(
            f"The history ends {day_date(last_day)}, before the first day to judge, "
            f"{day_date(first_day)}."
        )
    require_benchmark(book, first_day=first_day, last_day=last_day)
    measures = known_measures(book, first_day=first_day, cost_bps=rules.cost_bps)
    if not measures:
        raise ValueError("No wallet has enough closed copies to be ranked on these days.")
    score = score_order(book, measures)
    candidate = candidate_order(measures)
    score_picks = select_sources(book, rules, order=score, first_day=first_day)
    candidate_picks = select_sources(book, rules, order=candidate, first_day=first_day)
    random_picks = [
        select_sources(book, rules, order=score, first_day=first_day, picks_seed=number)
        for number in range(seed, seed + portfolios)
    ]
    openings = positions_by_opening(book)

    def view(marked: CopyBook) -> MarketView:
        later = later_results(marked, rules, measures)

        def total(picks: Selection) -> float:
            return replay_portfolio(marked, rules, picks, openings=openings).total

        random_totals = [total(picks) for picks in random_picks]

        def judge(order: DayOrder, picks: Selection) -> RankingView:
            daily = daily_correlations(order, later)
            weeks = weekly_means(daily, first_day=first_day)
            result = total(picks)
            return RankingView(
                judged_days=len(daily),
                correlation=fmean(weeks) if weeks else None,
                correlation_t=t_value(weeks),
                total=result,
                beaten=sum(other < result for other in random_totals) / portfolios,
            )

        return MarketView(
            random_mean=fmean(random_totals),
            score=judge(score, score_picks),
            candidate=judge(candidate, candidate_picks),
        )

    return RankingComparison(
        first_day=first_day,
        last_day=last_day,
        lag_ms=book.lag_ms,
        cost_bps=rules.cost_bps,
        sources=rules.sources,
        portfolios=portfolios,
        wallets=fmean(len(by_wallet) for by_wallet in measures.values()),
        benchmark_return=benchmark_return(book, first_day=first_day),
        as_copied=view(book),
        without_market=view(replace(book, gross=market_neutral_gross(book))),
    )


def known_measures(
    book: CopyBook, *, first_day: int, cost_bps: float
) -> dict[int, dict[str, CopyMeasures]]:
    """The measures of every wallet that can be ranked, by the day they were known."""

    records = wallet_records(book, cost_bps=cost_bps)
    known: dict[int, dict[str, CopyMeasures]] = {}
    for scored_day, snapshots in sorted(book.snapshots.items()):
        day = scored_day + 1
        if not first_day <= day <= book.last_day:
            continue
        for item in snapshots:
            record = records.get(item.wallet)
            if record is None or item.account_value < MIN_ACCOUNT_VALUE_USD:
                continue
            measures = measures_at(
                record, day=day, first_day=book.first_day, account_value=item.account_value
            )
            if measures is not None:
                known.setdefault(day, {})[item.wallet] = measures
    return known


def score_order(book: CopyBook, measures: Mapping[int, Mapping[str, CopyMeasures]]) -> DayOrder:
    """The stored scores of the same wallets."""

    return {
        day: {
            item.wallet: item.ranks[0]
            for item in book.snapshots[day - 1]
            if item.wallet in by_wallet
        }
        for day, by_wallet in measures.items()
    }


def later_results(
    book: CopyBook, rules: ReplayRules, measures: Mapping[int, Mapping[str, CopyMeasures]]
) -> DayOrder:
    """What the copies opened in the next days earned after costs, by share of the account.

    Copies are marked to the end of the history. Days whose copies are not all
    opened yet, and wallets that opened none, have no result.
    """

    by_wallet: dict[str, list[tuple[CopiedPosition, float]]] = {}
    cost = rules.cost_bps / 10_000
    for position in book.positions:
        if position.rows:
            rows = slice(position.first_row, position.first_row + position.rows)
            profit = sum(book.gross[rows]) - sum(book.turnover[rows]) * cost
            by_wallet.setdefault(position.wallet, []).append((position, profit))
    later: DayOrder = {}
    for day, ranked in measures.items():
        if day + RESULT_DAYS > book.last_day + 1:
            continue
        start, end = day * DAY_MS, (day + RESULT_DAYS) * DAY_MS
        for item in book.snapshots[day - 1]:
            if item.wallet not in ranked:
                continue
            results = [
                profit
                * min(1.0, rules.exposure_cap * item.account_value / position.peak_notional)
                / item.account_value
                for position, profit in by_wallet.get(item.wallet, ())
                if start <= position.opened_ms < end and position.peak_notional > 0
            ]
            if results:
                later.setdefault(day, {})[item.wallet] = sum(results)
    return later


def daily_correlations(order: DayOrder, later: DayOrder) -> dict[int, float]:
    """Rank correlation with the later result on every day with enough wallets."""

    daily: dict[int, float] = {}
    for day, results in later.items():
        if len(results) < MIN_WALLETS:
            continue
        ranks = relative_ranks([order[day][wallet] for wallet in results])
        try:
            daily[day] = correlation(ranks, relative_ranks(list(results.values())))
        except StatisticsError:  # All wallets alike have no order.
            continue
    return daily


def weekly_means(daily: Mapping[int, float], *, first_day: int) -> list[float]:
    """The mean of each week; days within a week share most of their results."""

    weeks: dict[int, list[float]] = {}
    for day, value in daily.items():
        weeks.setdefault((day - first_day) // DAYS_PER_WEEK, []).append(value)
    return [fmean(values) for values in weeks.values()]


def market_neutral_gross(book: CopyBook) -> array[float]:
    """Daily profit less what the held value made by moving with the benchmark."""

    return array(
        "d", (gross - market for gross, market in zip(book.gross, book.market, strict=True))
    )


def require_benchmark(book: CopyBook, *, first_day: int, last_day: int) -> None:
    """Refuse days whose market move is unknown: they would pass for market neutral."""

    for day in range(first_day - 1, last_day + 1):
        if day not in book.benchmark_days:
            raise ValueError(
                f"The history has no {BENCHMARK_COIN} price on {day_date(day)}, so the "
                "market's own move cannot be taken out."
            )
