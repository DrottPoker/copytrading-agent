"""What copying a wallet had earned when a day began, and a candidate ranking built on it.

The candidate is frozen: its measures, window and limits were chosen on days up
to ``CANDIDATE_CHOSEN_THROUGH``, so only later days can test it. Changing any of
them makes a new candidate that needs a new date and new days.
"""

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from itertools import accumulate
from statistics import fmean, median, pstdev

from app.services.replay_copies import CopyBook
from app.services.replay_history import DAY_MS

CANDIDATE_CHOSEN_THROUGH = date(2026, 12, 22)
MEASURE_WINDOW_DAYS = 60
MIN_CLOSED_COPIES = 20
# One extreme copy cannot carry the mean return of the others.
RETURN_FLOOR = -0.05
RETURN_CEILING = 0.10
PROFIT_FACTOR_CEILING = 20.0

# Values by UTC day and wallet; a higher value ranks first.
DayOrder = dict[int, dict[str, float]]


@dataclass(frozen=True, slots=True)
class CopyMeasures:
    """Six views of steady profit after copy costs; higher is better in all."""

    # Mean return of a copy over its standard error.
    return_t: float
    win_rate: float
    median_return: float
    profit_factor: float
    # Mean day over the spread of the days, with open copies marked.
    daily_sharpe: float
    # Largest fall from a peak as a negative share of the account.
    drawdown: float

    def values(self) -> tuple[float, ...]:
        return (
            self.return_t,
            self.win_rate,
            self.median_return,
            self.profit_factor,
            self.daily_sharpe,
            self.drawdown,
        )


@dataclass(slots=True)
class WalletRecord:
    """The copies of one wallet: profit by day, and each closed copy by the day it closed."""

    daily: list[float]
    # Closing day, profit after costs, and return on the money it entered with.
    closed: list[tuple[int, float, float]] = field(default_factory=list)


def wallet_records(book: CopyBook, *, cost_bps: float) -> dict[str, WalletRecord]:
    cost = cost_bps / 10_000
    days = book.last_day - book.first_day + 1
    records: dict[str, WalletRecord] = {}
    for position in book.positions:
        if not position.rows:
            continue
        record = records.setdefault(position.wallet, WalletRecord(daily=[0.0] * days))
        profit = traded = 0.0
        for offset in range(position.rows):
            row = position.first_row + offset
            earned = book.gross[row] - book.turnover[row] * cost
            record.daily[position.first_day - book.first_day + offset] += earned
            profit += earned
            traded += book.turnover[row]
        if position.ended_ms is not None and traded > 0:
            # A copy made just before midnight can close the day after its source.
            closed_day = max(position.ended_ms // DAY_MS, position.first_day + position.rows - 1)
            record.closed.append((closed_day, profit, profit / (traded / 2)))
    for record in records.values():
        record.closed.sort()
    return records


def measures_at(
    record: WalletRecord, *, day: int, first_day: int, account_value: float
) -> CopyMeasures | None:
    """The measures known as ``day`` begins; None with too few closed copies to judge."""

    start = day - MEASURE_WINDOW_DAYS
    first = bisect_left(record.closed, start, key=closing_day)
    closed = record.closed[first : bisect_left(record.closed, day, key=closing_day)]
    daily = record.daily[max(0, start - first_day) : max(0, day - first_day)]
    if len(closed) < MIN_CLOSED_COPIES or not daily:
        return None
    returns = [item for _, _, item in closed]
    capped = [min(max(item, RETURN_FLOOR), RETURN_CEILING) for item in returns]
    capped_spread, daily_spread = pstdev(capped), pstdev(daily)
    if capped_spread == 0 or daily_spread == 0:
        return None
    won = sum(profit for _, profit, _ in closed if profit > 0)
    lost = -sum(profit for _, profit, _ in closed if profit < 0)
    return CopyMeasures(
        return_t=fmean(capped) / capped_spread * len(capped) ** 0.5,
        win_rate=sum(item > 0 for item in returns) / len(returns),
        median_return=median(returns),
        profit_factor=min(won / lost, PROFIT_FACTOR_CEILING) if lost > 0 else PROFIT_FACTOR_CEILING,
        daily_sharpe=fmean(daily) / daily_spread,
        drawdown=-largest_fall(daily) / account_value,
    )


def closing_day(copy: tuple[int, float, float]) -> int:
    return copy[0]


def largest_fall(changes: Sequence[float]) -> float:
    fall = peak = 0.0
    for total in accumulate(changes):
        peak = max(peak, total)
        fall = max(fall, peak - total)
    return fall


def candidate_order(measures: Mapping[int, Mapping[str, CopyMeasures]]) -> DayOrder:
    """The mean of each wallet's ranks in the six measures, among the wallets of the day."""

    order: DayOrder = {}
    for day, by_wallet in measures.items():
        columns = zip(*(item.values() for item in by_wallet.values()), strict=True)
        ranks = [relative_ranks(column) for column in columns]
        order[day] = {
            wallet: fmean(column[number] for column in ranks)
            for number, wallet in enumerate(by_wallet)
        }
    return order


def relative_ranks(values: Sequence[float]) -> list[float]:
    """Ranks from 0 for the lowest value to 1 for the highest; equal values share theirs."""

    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    first = 0
    while first < len(order):
        last = first
        while last + 1 < len(order) and values[order[last + 1]] == values[order[first]]:
            last += 1
        for index in order[first : last + 1]:
            ranks[index] = (first + last) / 2 / max(len(values) - 1, 1)
        first = last + 1
    return ranks
