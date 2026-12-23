"""Copies of every stored source position, made late and marked daily.

Each source position, from flat to flat in one coin and side, is mirrored
``lag_ms`` after the source at the price the coin last traded at among all
stored fills. A source that is already flat again by then is never copied, as
in the copy engine. The result keeps gross profit and turnover apart, so one
book answers any question about costs, selection and exits. What the copies made
by moving with the benchmark is kept next to it, from trade to trade.
"""

from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from app.services.replay_history import DAY_MS, FillSeries, ReplayHistory, ScoreSnapshot
from app.services.source_holding import typical_hold_ms

HOUR_MS = 3_600_000
# Positions below this share of the largest one are rounding residue.
RESIDUE = 1e-6
BENCHMARK_COIN = "BTC"


class SourceMove(NamedTuple):
    """All fills of a wallet in a coin at one millisecond."""

    time: int
    price: float
    before: float
    after: float


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """The moves of one source position, both ends included."""

    first: int
    last: int
    side: int
    # False when the closing fill was never stored.
    closed: bool


@dataclass(frozen=True, slots=True)
class PricePath:
    """The prices a coin traded at, in time order."""

    times: Sequence[int] = ()
    prices: Sequence[float] = ()

    def at(self, time: int) -> float | None:
        """The last price at ``time``, None before the first trade."""

        index = bisect_right(self.times, time) - 1
        return self.prices[index] if index >= 0 else None


@dataclass(slots=True)
class CopiedPosition:
    wallet: str
    coin: str
    side: int
    opened_ms: int
    # When the source closed, or when the wallet stopped being followed; None while open.
    ended_ms: int | None
    source_closed: bool
    entry_notional: float
    # Largest value of the copy, at the source's size.
    peak_notional: float
    # Rows of the copy in the book; no rows when the source was flat again too soon.
    first_day: int
    first_row: int
    rows: int


@dataclass(slots=True)
class CopyBook:
    """Every copy at the source's own size, one row per position and UTC day."""

    first_day: int
    last_day: int
    lag_ms: int
    positions: list[CopiedPosition] = field(default_factory=list)
    gross: array[float] = field(default_factory=lambda: array("d"))
    turnover: array[float] = field(default_factory=lambda: array("d"))
    # The part of the gross profit the copy would have made held in the benchmark coin.
    market: array[float] = field(default_factory=lambda: array("d"))
    # Value held at the end of the day.
    exposure: array[float] = field(default_factory=lambda: array("d"))
    # Notional the source had entered by the end of the day.
    entered: array[float] = field(default_factory=lambda: array("d"))
    snapshots: dict[int, list[ScoreSnapshot]] = field(default_factory=dict)
    # Typical holding hours by wallet and day, from what was known when the day began.
    hold_hours: dict[tuple[str, int], float] = field(default_factory=dict)
    benchmark: list[float | None] = field(default_factory=list)
    # Days the benchmark coin traded on; on other days its last price is stale.
    benchmark_days: set[int] = field(default_factory=set)


def build_copy_book(history: ReplayHistory, *, lag_ms: int, window_days: int) -> CopyBook:
    """Mirror every source position; empties ``history.fills`` to keep memory low."""

    if not history.fills or not history.snapshots:
        raise ValueError("The history holds no fills or no score snapshots.")
    series = [item for wallets in history.fills.values() for item in wallets.values()]
    book = CopyBook(
        first_day=min(min(item.times) for item in series) // DAY_MS,
        last_day=max(max(item.times) for item in series) // DAY_MS,
        lag_ms=lag_ms,
        snapshots=history.snapshots,
    )
    del series
    book.benchmark = [None] * (book.last_day - book.first_day + 1)
    benchmark = PricePath()
    # The benchmark comes first: every other copy is measured against its prices.
    for coin in sorted(history.fills, key=lambda name: (name != BENCHMARK_COIN, name)):
        moves = {wallet: source_moves(series) for wallet, series in history.fills.pop(coin).items()}
        traded = sorted((move.time, move.price) for items in moves.values() for move in items)
        times = [time for time, _ in traded]
        prices = [price for _, price in traded]
        closes = daily_closes(times, prices, first_day=book.first_day, last_day=book.last_day)
        if coin == BENCHMARK_COIN:
            book.benchmark = closes
            book.benchmark_days = {time // DAY_MS for time in times}
            benchmark = PricePath(times, prices)
        for wallet, items in moves.items():
            add_wallet_copies(
                book,
                wallet=wallet,
                coin=coin,
                moves=items,
                times=times,
                prices=prices,
                closes=closes,
                benchmark=benchmark,
                archived_ms=history.archived_ms.get(wallet),
            )
    book.hold_hours = typical_hold_by_day(book, window_days=window_days)
    return book


def source_moves(series: FillSeries) -> list[SourceMove]:
    """The fills in time order, those of one millisecond as one move."""

    times, sizes, prices, starts = series.times, series.sizes, series.prices, series.starts
    order = sorted(range(len(times)), key=times.__getitem__)
    raw: list[tuple[int, float, float, float]] = []
    held = 0.0
    index = 0
    while index < len(order):
        time = times[order[index]]
        change = traded = notional = 0.0
        low, high = float("inf"), float("-inf")
        while index < len(order) and times[order[index]] == time:
            fill = order[index]
            start = starts[fill]
            if start != start:  # Not reported: go on from the position so far.
                start = held + change
            low, high = min(low, start), max(high, start)
            change += sizes[fill]
            traded += abs(sizes[fill])
            notional += abs(sizes[fill]) * prices[fill]
            index += 1
        if traded <= 0:
            continue
        # Fills of one millisecond have no order of their own. A net buy began
        # at the lowest reported position, a net sell at the highest.
        before = low if change >= 0 else high
        held = before + change
        raw.append((time, notional / traded, before, held))
    residue = RESIDUE * max((max(abs(b), abs(a)) for _, _, b, a in raw), default=0.0)
    return [
        SourceMove(
            time=time,
            price=price,
            before=0.0 if abs(before) < residue else before,
            after=0.0 if abs(after) < residue else after,
        )
        for time, price, before, after in raw
    ]


def source_spans(moves: Sequence[SourceMove]) -> Iterator[SourceSpan]:
    """Positions the source opened from flat or by turning around.

    A position it already held at its first stored fill is left out, because
    the engine never copies one either.
    """

    first = side = 0
    is_open = False
    for index, move in enumerate(moves):
        before, after = sign(move.before), sign(move.after)
        if after != 0 and before != after:
            if is_open:
                # A turn closes the old side. From flat, the close was never stored.
                turned = before == side
                yield SourceSpan(first, index if turned else index - 1, side, closed=turned)
            first, side, is_open = index, after, True
        elif is_open and after != side:
            yield SourceSpan(first, index, side, closed=True)
            is_open = False
    if is_open:
        yield SourceSpan(first, len(moves) - 1, side, closed=False)


def add_wallet_copies(
    book: CopyBook,
    *,
    wallet: str,
    coin: str,
    moves: Sequence[SourceMove],
    times: Sequence[int],
    prices: Sequence[float],
    closes: Sequence[float | None],
    benchmark: PricePath,
    archived_ms: int | None,
) -> None:
    spans = list(source_spans(moves))
    if not spans:
        return
    # What the source holds, and the price, when the copy of each move is made.
    seen: list[int] = []
    following = 0
    for move in moves:
        while following + 1 < len(moves) and moves[following + 1].time <= move.time + book.lag_ms:
            following += 1
        seen.append(following)
    for number, span in enumerate(spans):
        opened_ms = moves[span.first].time
        ended_ms: int | None = moves[span.last].time
        if not span.closed:
            next_opened = moves[spans[number + 1].first].time if number + 1 < len(spans) else None
            ended_ms = min(
                (time for time in (next_opened, archived_ms) if time is not None), default=None
            )
            if ended_ms is not None:
                ended_ms = max(ended_ms, moves[span.last].time)
        entries: list[tuple[int, float]] = []
        trades: list[tuple[int, float, float, float]] = []
        source_size = copy_size = 0.0
        for index in range(span.first, span.last + 1):
            move = moves[index]
            size = move.after * span.side if sign(move.after) == span.side else 0.0
            if size > source_size:
                entries.append((move.time, (size - source_size) * move.price))
            source_size = size
            ahead = moves[seen[index]].after if seen[index] <= span.last else 0.0
            target = ahead * span.side if sign(ahead) == span.side else 0.0
            if target != copy_size:
                time = move.time + book.lag_ms
                price = prices[bisect_right(times, time) - 1]
                trades.append((time, target - copy_size, price, target))
                copy_size = target
        entry_notional = sum(notional for _, notional in entries)
        if entry_notional <= 0:
            continue
        position = CopiedPosition(
            wallet=wallet,
            coin=coin,
            side=span.side,
            opened_ms=opened_ms,
            ended_ms=ended_ms,
            source_closed=span.closed,
            entry_notional=entry_notional,
            peak_notional=max((held * price for _, _, price, held in trades), default=0.0),
            first_day=min(trades[0][0] // DAY_MS, book.last_day) if trades else 0,
            first_row=len(book.gross),
            rows=0,
        )
        if trades:
            add_daily_rows(book, position, trades=trades, entries=entries, closes=closes)
            add_market_profit(book, position, trades=trades, closes=closes, benchmark=benchmark)
        book.positions.append(position)


def add_daily_rows(
    book: CopyBook,
    position: CopiedPosition,
    *,
    trades: Sequence[tuple[int, float, float, float]],
    entries: Sequence[tuple[int, float]],
    closes: Sequence[float | None],
) -> None:
    """Mark one copy at the end of each day until it closes or the data ends."""

    first, side = position.first_day, position.side
    last = min(trades[-1][0] // DAY_MS, book.last_day)
    left_open = trades[-1][3] > 0
    if left_open:
        ended = position.ended_ms
        last = max(
            last, min(ended // DAY_MS, book.last_day) if ended is not None else book.last_day
        )
    days = last - first + 1
    gross, turnover, entered = [0.0] * days, [0.0] * days, [0.0] * days
    held: list[float | None] = [None] * days
    for time, change, price, size in trades:
        row = min(time // DAY_MS, last) - first
        gross[row] -= side * change * price
        turnover[row] += abs(change) * price
        held[row] = size
    for time, notional in entries:
        entered[min(max(time // DAY_MS, first), last) - first] += notional
    size = value = total = 0.0
    for row in range(days):
        traded_to = held[row]
        if traded_to is not None:
            size = traded_to
        close = closes[first + row - book.first_day]
        value, previous = size * (close or 0.0), value
        gross[row] += side * (value - previous)
        total += entered[row]
        entered[row] = total
        if row == days - 1 and left_open and position.ended_ms is not None:
            # The source is no longer followed: leave at the day's last price.
            turnover[row] += value
            value = 0.0
        book.exposure.append(value)
    book.gross.extend(gross)
    book.turnover.extend(turnover)
    book.entered.extend(entered)
    position.rows = days


def add_market_profit(
    book: CopyBook,
    position: CopiedPosition,
    *,
    trades: Sequence[tuple[int, float, float, float]],
    closes: Sequence[float | None],
    benchmark: PricePath,
) -> None:
    """The profit of each row if the held value had moved with the benchmark.

    Counted between the copy's own trades and the ends of the days, so a copy
    that opens and closes within a day is measured like any other.
    """

    held = 0.0
    before: float | None = None
    following = 0
    for row in range(position.rows):
        index = position.first_day + row - book.first_day
        day_end = (position.first_day + row + 1) * DAY_MS
        last_row = row == position.rows - 1
        earned = 0.0
        while following < len(trades) and (last_row or trades[following][0] < day_end):
            time, _, price, size = trades[following]
            now = benchmark.at(time)
            earned += held * market_return(before, now)
            # From here on the copy holds what it traded to, at the coin's own price.
            held, before = size * price, now
            following += 1
        closing = book.benchmark[index]
        earned += held * market_return(before, closing)
        size = trades[following - 1][3]
        held, before = size * (closes[index] or 0.0), closing
        book.market.append(position.side * earned)


def market_return(before: float | None, after: float | None) -> float:
    return after / before - 1 if before and after else 0.0


def daily_closes(
    times: Sequence[int], prices: Sequence[float], *, first_day: int, last_day: int
) -> list[float | None]:
    """The last price at the end of each day, None before the first trade."""

    closes: list[float | None] = []
    for day in range(first_day, last_day + 1):
        index = bisect_left(times, (day + 1) * DAY_MS) - 1
        closes.append(prices[index] if index >= 0 else None)
    return closes


def typical_hold_by_day(book: CopyBook, *, window_days: int) -> dict[tuple[str, int], float]:
    """Each scored wallet's typical holding time as the next day begins.

    The same figure scoring stores: positions closed within the window by
    duration and open ones by their age, with the notional entered so far.
    """

    by_wallet: dict[str, list[CopiedPosition]] = {}
    for position in book.positions:
        by_wallet.setdefault(position.wallet, []).append(position)
    for positions in by_wallet.values():
        positions.sort(key=lambda position: position.opened_ms)
    hold_hours: dict[tuple[str, int], float] = {}
    for scored_day, snapshots in book.snapshots.items():
        day = scored_day + 1
        now = day * DAY_MS
        window_start = now - window_days * DAY_MS
        for snapshot in snapshots:
            holds: list[tuple[int, float]] = []
            for position in by_wallet.get(snapshot.wallet, ()):
                if position.opened_ms >= now:
                    break
                ended = position.ended_ms
                if ended is not None and ended <= now:
                    if ended >= window_start:
                        holds.append((ended - position.opened_ms, position.entry_notional))
                elif position.rows and position.first_day < day:
                    row = min(day - 1 - position.first_day, position.rows - 1)
                    entered = book.entered[position.first_row + row]
                    holds.append((now - position.opened_ms, entered))
            held = typical_hold_ms(holds)
            if held is not None:
                hold_hours[(snapshot.wallet, day)] = held / HOUR_MS
    return hold_hours


def sign(value: float) -> int:
    return (value > 0) - (value < 0)
