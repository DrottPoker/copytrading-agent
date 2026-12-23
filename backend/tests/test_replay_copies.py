"""Source positions rebuilt from stored fills, and their late daily marked copies."""

import gzip
from pathlib import Path

import pytest

from app.services.replay_copies import CopyBook, build_copy_book, source_moves, source_spans
from app.services.replay_history import (
    DAY_MS,
    HEADER,
    FillSeries,
    ReplayHistory,
    ScoreSnapshot,
    read_history,
)

SOURCE = "0xsource"
OTHER = "0xother"
MISSING = float("nan")
HOUR_MS = 3_600_000
LAG_MS = 2_500

# Time, signed size, price, signed position before the fill.
Fill = tuple[int, float, float, float]


def series(*fills: Fill) -> FillSeries:
    result = FillSeries()
    for time, size, price, start in fills:
        result.times.append(time)
        result.sizes.append(size)
        result.prices.append(price)
        result.starts.append(start)
    return result


def book(
    *fills: Fill,
    trades: tuple[Fill, ...] = (),
    archived_ms: int | None = None,
    scored_days: tuple[int, ...] = (0,),
) -> CopyBook:
    """One source in one coin; ``trades`` of another wallet move the coin's price."""

    history = ReplayHistory(
        archived_ms={SOURCE: archived_ms} if archived_ms is not None else {},
        snapshots={
            day: [ScoreSnapshot(wallet=SOURCE, ranks=(80.0,) * 6, account_value=10_000.0)]
            for day in scored_days
        },
        fills={"BTC": {SOURCE: series(*fills)}},
    )
    if trades:
        history.fills["BTC"][OTHER] = series(*trades)
    return build_copy_book(history, lag_ms=LAG_MS, window_days=60)


def rows(result: CopyBook, name: str) -> list[float]:
    [position] = [item for item in result.positions if item.wallet == SOURCE]
    values = getattr(result, name)
    return list(values[position.first_row : position.first_row + position.rows])


def test_fills_of_one_millisecond_are_one_move_at_their_average_price() -> None:
    moves = source_moves(series((2, 1.0, 110.0, 1.0), (2, 1.0, 100.0, 0.0), (5, -2.0, 120.0, 2.0)))

    assert [tuple(move) for move in moves] == [(2, 105.0, 0.0, 2.0), (5, 120.0, 2.0, 0.0)]


def test_a_fill_without_a_reported_position_continues_from_the_last_one() -> None:
    moves = source_moves(series((1, 2.0, 100.0, 0.0), (2, -2.0, 100.0, MISSING)))

    assert moves[1].before == 2.0
    assert moves[1].after == 0.0


def test_a_position_starts_from_flat_or_a_turn_and_a_turn_closes_the_old_side() -> None:
    held_before = (1, 1.0, 100.0, 5.0)
    closed = (2, -6.0, 100.0, 6.0)
    opened = (3, 2.0, 100.0, 0.0)
    turned = (4, -5.0, 100.0, 2.0)
    spans = list(source_spans(source_moves(series(held_before, closed, opened, turned))))

    assert [(span.first, span.last, span.side, span.closed) for span in spans] == [
        (2, 3, 1, True),
        (3, 3, -1, False),
    ]


def test_a_close_that_was_never_stored_ends_the_position_unclosed() -> None:
    spans = list(source_spans(source_moves(series((1, 1.0, 100.0, 0.0), (9, 1.0, 90.0, 0.0)))))

    assert [(span.first, span.last, span.closed) for span in spans] == [
        (0, 0, False),
        (1, 1, False),
    ]


def test_a_copy_pays_the_price_the_market_had_when_it_was_made() -> None:
    result = book(
        (HOUR_MS, 1.0, 100.0, 0.0),
        (2 * HOUR_MS, -1.0, 110.0, 1.0),
        trades=((HOUR_MS + 2_000, 1.0, 103.0, 0.0), (2 * HOUR_MS + 3_000, 1.0, 50.0, 1.0)),
    )

    # Bought at 103 two seconds late; the trade at 50 came after the exit.
    assert rows(result, "gross") == [pytest.approx(7.0)]
    assert rows(result, "turnover") == [pytest.approx(213.0)]
    assert rows(result, "exposure") == [0.0]


def test_a_source_that_is_flat_again_before_the_copy_is_never_copied() -> None:
    result = book((HOUR_MS, 1.0, 100.0, 0.0), (HOUR_MS + LAG_MS, -1.0, 110.0, 1.0))

    [position] = result.positions
    assert position.rows == 0
    assert position.entry_notional == 100.0
    assert not result.gross


def test_a_copy_is_marked_at_the_last_price_of_every_day() -> None:
    result = book(
        (HOUR_MS, -2.0, 100.0, 0.0),
        (DAY_MS + HOUR_MS, -1.0, 80.0, -2.0),
        (2 * DAY_MS + HOUR_MS, 3.0, 70.0, -3.0),
        trades=((23 * HOUR_MS, 1.0, 90.0, 0.0), (DAY_MS + 23 * HOUR_MS, 1.0, 60.0, 1.0)),
    )

    # Short 2 from 100 to 90, then to 80, then short 3 down to 60 and out at 70.
    assert rows(result, "gross") == [pytest.approx(value) for value in (20.0, 80.0, -30.0)]
    assert rows(result, "turnover") == [pytest.approx(value) for value in (200.0, 80.0, 210.0)]
    assert rows(result, "exposure") == [pytest.approx(value) for value in (180.0, 180.0, 0.0)]
    assert rows(result, "entered") == [pytest.approx(value) for value in (200.0, 280.0, 280.0)]


def test_a_copy_leaves_at_the_day_price_when_its_source_is_archived() -> None:
    result = book(
        (HOUR_MS, 1.0, 100.0, 0.0),
        trades=((DAY_MS + HOUR_MS, 1.0, 120.0, 0.0), (3 * DAY_MS, 1.0, 10.0, 1.0)),
        archived_ms=DAY_MS + 2 * HOUR_MS,
    )

    [position] = [item for item in result.positions if item.wallet == SOURCE]
    assert not position.source_closed
    assert rows(result, "gross") == [pytest.approx(0.0), pytest.approx(20.0)]
    assert rows(result, "turnover") == [pytest.approx(100.0), pytest.approx(120.0)]
    assert rows(result, "exposure") == [pytest.approx(100.0), 0.0]


def test_the_typical_holding_time_never_looks_ahead() -> None:
    result = book(
        (0, 1.0, 100.0, 0.0),
        (2 * HOUR_MS, -1.0, 100.0, 1.0),
        (20 * HOUR_MS, 3.0, 100.0, 0.0),
        (44 * HOUR_MS, 7.0, 100.0, 3.0),
        (68 * HOUR_MS, -10.0, 100.0, 10.0),
        scored_days=(0, 1, 2),
    )

    # The large position is 4 hours old after one day, 28 after two, and closes after 48.
    assert result.hold_hours == {(SOURCE, 1): 4.0, (SOURCE, 2): 28.0, (SOURCE, 3): 48.0}


def test_positions_closed_before_the_window_do_not_count() -> None:
    history = ReplayHistory(
        snapshots={9: [ScoreSnapshot(wallet=SOURCE, ranks=(80.0,) * 6, account_value=10_000.0)]},
        fills={"BTC": {SOURCE: series((0, 1.0, 100.0, 0.0), (HOUR_MS, -1.0, 100.0, 1.0))}},
    )

    assert build_copy_book(history, lag_ms=0, window_days=5).hold_hours == {}


def write_export(path: Path, *lines: str) -> Path:
    path.write_bytes(gzip.compress("\n".join([HEADER, *lines, ""]).encode()))
    return path


def test_an_export_reads_back(tmp_path: Path) -> None:
    history = read_history(
        write_export(
            tmp_path / "history.replay.csv.gz",
            f"w,{SOURCE},",
            f"w,{OTHER},5000",
            f"s,1970-01-03,{SOURCE},71.5,1,2,3,4,,10000.5",
            f"f,{SOURCE},xyz:GOLD,7,-0.5,2000,0.5",
            f"f,{SOURCE},xyz:GOLD,9,0.25,2100,",
            "end",
        )
    )

    assert history.archived_ms == {OTHER: 5000}
    [snapshot] = history.snapshots[2]
    assert (snapshot.wallet, snapshot.account_value) == (SOURCE, 10000.5)
    assert snapshot.ranks[:5] == (71.5, 1.0, 2.0, 3.0, 4.0)
    assert snapshot.ranks[5] != snapshot.ranks[5]
    fills = history.fills["xyz:GOLD"][SOURCE]
    assert (list(fills.times), list(fills.sizes)) == ([7, 9], [-0.5, 0.25])
    assert history.fill_count == 2


def test_a_broken_export_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="incomplete"):
        read_history(write_export(tmp_path / "cut.csv.gz", f"w,{SOURCE},"))
    other = tmp_path / "other.csv.gz"
    other.write_bytes(gzip.compress(b"something else\n"))
    with pytest.raises(ValueError, match="not a strategy replay export"):
        read_history(other)


def market_book(*eth_fills: Fill, btc: tuple[Fill, ...]) -> CopyBook:
    """The source trades ETH while another wallet moves the price of BTC."""

    return build_copy_book(
        ReplayHistory(
            snapshots={0: [ScoreSnapshot(wallet=SOURCE, ranks=(80.0,) * 6, account_value=1e4)]},
            fills={"BTC": {OTHER: series(*btc)}, "ETH": {SOURCE: series(*eth_fills)}},
        ),
        lag_ms=0,
        window_days=60,
    )


def test_a_copy_within_a_day_knows_what_the_market_gave_it() -> None:
    btc = ((HOUR_MS, 1.0, 100.0, 0.0), (3 * HOUR_MS, 1.0, 110.0, 1.0), (9 * HOUR_MS, 1, 50.0, 2.0))
    long = market_book((2 * HOUR_MS, 10.0, 20.0, 0.0), (4 * HOUR_MS, -10.0, 23.0, 10.0), btc=btc)
    short = market_book((2 * HOUR_MS, -10.0, 20.0, 0.0), (4 * HOUR_MS, 10.0, 23.0, -10.0), btc=btc)

    # BTC rose 10% while the copy held 200 USD. What it did later that day is not counted.
    assert (rows(long, "gross"), rows(long, "market")) == ([30.0], [pytest.approx(20.0)])
    assert (rows(short, "gross"), rows(short, "market")) == ([-30.0], [pytest.approx(-20.0)])


def test_the_market_part_follows_the_held_value_from_trade_to_trade() -> None:
    result = market_book(
        (2 * HOUR_MS, 10.0, 20.0, 0.0),
        (4 * HOUR_MS, 10.0, 30.0, 10.0),
        (DAY_MS + 5 * HOUR_MS, -20.0, 25.0, 20.0),
        btc=(
            (HOUR_MS, 1.0, 100.0, 0.0),
            (3 * HOUR_MS, 1.0, 110.0, 1.0),
            (5 * HOUR_MS, 1.0, 99.0, 2.0),
            (DAY_MS + HOUR_MS, 1.0, 198.0, 3.0),
            (DAY_MS + 9 * HOUR_MS, 1.0, 10.0, 4.0),
        ),
    )

    # 200 USD rose 10%, then 600 USD fell 10%. Overnight 600 USD doubled.
    assert rows(result, "market") == pytest.approx([20.0 - 60.0, 600.0])
    assert result.benchmark_days == {0, 1}


def test_a_copy_of_the_benchmark_is_all_market() -> None:
    result = book(
        (HOUR_MS, 2.0, 100.0, 0.0),
        (5 * HOUR_MS, -1.0, 130.0, 2.0),
        (DAY_MS + HOUR_MS, -1.0, 90.0, 1.0),
        trades=((3 * HOUR_MS, 1.0, 120.0, 0.0), (20 * HOUR_MS, 1.0, 80.0, 1.0)),
    )

    assert rows(result, "market") == pytest.approx(rows(result, "gross"))


def test_without_a_benchmark_price_no_market_part_is_known() -> None:
    result = market_book(
        (2 * HOUR_MS, 10.0, 20.0, 0.0),
        (4 * HOUR_MS, -10.0, 23.0, 10.0),
        btc=((9 * HOUR_MS, 1.0, 100.0, 0.0),),
    )

    assert rows(result, "market") == [0.0]
    assert book((HOUR_MS, 1.0, 100.0, 0.0)).benchmark_days == {0}
