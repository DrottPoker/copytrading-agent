"""The frozen candidate ranking, and what it has to show on days it was not chosen on."""

import json
from array import array
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from app.cli import strategy_replay as cli
from app.services.replay_copies import CopiedPosition, CopyBook
from app.services.replay_history import DAY_MS, ScoreSnapshot, day_number
from app.services.replay_measures import (
    CopyMeasures,
    candidate_order,
    measures_at,
    relative_ranks,
    wallet_records,
)
from app.services.replay_ranking import (
    REQUIRED_DAYS,
    MarketView,
    RankingComparison,
    RankingView,
    Verdict,
    compare_rankings,
    daily_correlations,
    later_results,
    weekly_means,
)
from app.services.strategy_replay import ReplayRules, select_sources

ACCOUNT_VALUE = 10_000.0
FREE = ReplayRules(sources=1, retain_rank=1, cost_bps=0)
# Profit, turnover and the value held at the end of the day.
Row = tuple[float, float, float]


def empty_book(*, days: int) -> CopyBook:
    return CopyBook(
        first_day=0,
        last_day=days - 1,
        lag_ms=0,
        benchmark=[100.0] * days,
        benchmark_days=set(range(days)),
    )


def add_copy(book: CopyBook, wallet: str, first_day: int, *rows: Row, side: int = 1) -> None:
    """A copy that closes on its last row."""

    book.positions.append(
        CopiedPosition(
            wallet=wallet,
            coin="ETH",
            side=side,
            opened_ms=first_day * DAY_MS,
            ended_ms=(first_day + len(rows) - 1) * DAY_MS + 1,
            source_closed=True,
            entry_notional=rows[0][1],
            peak_notional=max(max(held, traded) for _, traded, held in rows),
            first_day=first_day,
            first_row=len(book.gross),
            rows=len(rows),
        )
    )
    for profit, traded, held in rows:
        book.gross.append(profit)
        book.turnover.append(traded)
        book.exposure.append(held)
        book.entered.append(traded)
        book.market.append(0.0)


def score_wallets(book: CopyBook, day: int, scores: dict[str, float]) -> None:
    """Scores stored on ``day``, which select the sources of the next one."""

    book.snapshots[day] = [
        ScoreSnapshot(wallet=wallet, ranks=(score,) * 6, account_value=ACCOUNT_VALUE)
        for wallet, score in scores.items()
    ]
    for wallet in scores:
        book.hold_hours[(wallet, day + 1)] = 24.0


def measured(book: CopyBook, *, day: int, cost_bps: float = 0) -> CopyMeasures | None:
    record = wallet_records(book, cost_bps=cost_bps)["a"]
    return measures_at(record, day=day, first_day=book.first_day, account_value=ACCOUNT_VALUE)


def test_equal_values_share_their_rank() -> None:
    assert relative_ranks([5.0, 1.0, 5.0, 9.0]) == pytest.approx([0.5, 0.0, 0.5, 1.0])
    assert relative_ranks([3.0]) == [0.0]


def test_the_candidate_measures_steady_profit_after_costs() -> None:
    book = empty_book(days=30)
    for day in range(20):
        # 1,000 USD in and out. A quarter of the copies lose 10, the others make 20 or 200.
        profit = -10.0 if day % 4 == 0 else 200.0 if day == 1 else 20.0
        add_copy(book, "a", day, (profit, 2_000.0, 0.0))

    known = measured(book, day=20, cost_bps=10)

    # Each copy pays 2 USD: 5 lose 12, 14 make 18 and one makes 198, capped at 10%.
    assert known is not None
    assert known.win_rate == 0.75
    assert known.median_return == pytest.approx(0.018)
    assert known.profit_factor == pytest.approx((14 * 18 + 198) / 60)
    assert known.drawdown == pytest.approx(-12 / ACCOUNT_VALUE)
    assert known.return_t == pytest.approx(2.7850, abs=1e-4)
    assert known.daily_sharpe == pytest.approx(0.4543, abs=1e-4)


def test_a_day_knows_only_the_copies_closed_before_it() -> None:
    book = empty_book(days=90)
    for day in range(20):
        add_copy(book, "a", day, (10.0 + day, 2_000.0, 0.0))

    assert measured(book, day=19) is None
    before = measured(book, day=20)
    add_copy(book, "a", 20, (-900.0, 2_000.0, 0.0))
    add_copy(book, "a", 19, (0.0, 1_000.0, 1_000.0), (-900.0, 1_000.0, 0.0))

    assert before is not None
    assert measured(book, day=20) == before
    assert measured(book, day=21) != before
    # The first copies have left the window, and too few are left to judge.
    assert measured(book, day=63) is None


def test_the_candidate_is_the_mean_of_the_ranks() -> None:
    low = CopyMeasures(1, 0.4, 0.01, 1, 0.1, -0.2)
    high = CopyMeasures(2, 0.6, 0.02, 2, 0.2, -0.1)
    mixed = replace(low, win_rate=0.8, drawdown=-0.05)

    order = candidate_order({3: {"low": low, "high": high, "mixed": mixed}})

    assert order[3]["low"] == pytest.approx((4 * 0.25) / 6)
    assert order[3]["high"] == pytest.approx((4 * 1.0 + 2 * 0.5) / 6)
    assert order[3]["mixed"] == pytest.approx((4 * 0.25 + 2 * 1.0) / 6)


def test_the_market_move_is_taken_out_of_the_profit() -> None:
    book = steady_and_lucky_wallets(days=50)
    # What the steady wallets earn is what they would have made in BTC.
    book.market[:] = array(
        "d", (gross if row % 20 < 10 else 0.0 for row, gross in enumerate(book.gross))
    )
    rules = ReplayRules(sources=5, retain_rank=6, cost_bps=0)

    report = compare_rankings(book, rules, first_day=0, portfolios=5, seed=1)

    assert report.as_copied.candidate.total > 0
    assert report.without_market.candidate.total == pytest.approx(0)
    assert report.without_market.score.total == report.as_copied.score.total


def test_a_later_result_counts_the_copies_of_the_next_week() -> None:
    book = empty_book(days=20)
    score_wallets(book, 4, {"a": 60.0, "idle": 60.0})
    score_wallets(book, 13, {"a": 60.0})
    add_copy(book, "a", 4, (7.0, 1_000.0, 0.0))
    add_copy(book, "a", 5, (100.0, 1_000.0, 0.0))
    # Six times the account is scaled down to three.
    add_copy(book, "a", 11, (600.0, 60_000.0, 0.0))
    add_copy(book, "a", 12, (7.0, 1_000.0, 0.0))
    add_copy(book, "a", 15, (7.0, 1_000.0, 0.0))
    known = CopyMeasures(1, 1, 1, 1, 1, 1)

    later = later_results(book, FREE, {5: {"a": known, "idle": known}, 14: {"a": known}})

    # The week from day 14 has not ended.
    assert later == {5: {"a": pytest.approx((100.0 + 300.0) / ACCOUNT_VALUE)}}


def test_correlations_are_averaged_by_week_and_need_enough_wallets() -> None:
    wallets = {f"w{number}": float(number) for number in range(12)}
    reverse = {wallet: -value for wallet, value in wallets.items()}
    few = dict(list(wallets.items())[:11])
    order = dict.fromkeys((0, 1, 6, 7, 8), wallets)

    daily = daily_correlations(
        order, {0: wallets, 1: reverse, 6: wallets, 7: reverse, 8: dict.fromkeys(wallets, 1.0)}
    )

    # Day eight has no order in its results.
    assert daily == pytest.approx({0: 1.0, 1: -1.0, 6: 1.0, 7: -1.0})
    assert weekly_means(daily, first_day=0) == pytest.approx([1 / 3, -1.0])
    assert daily_correlations(order, {0: few}) == {}


def test_an_order_replaces_the_score_and_its_minimum() -> None:
    book = empty_book(days=4)
    for day in range(3):
        score_wallets(book, day, {"a": 90.0, "b": 10.0, "c": 95.0})

    ranked = select_sources(book, FREE, order={2: {"a": 1.0, "b": 2.0}}, first_day=2)
    drawn = select_sources(book, FREE, order={2: {"b": 1.0}}, first_day=2, picks_seed=1)

    # Day three has scores but no order, so nobody can be chosen.
    assert [list(ranked[day].account_values) for day in (2, 3)] == [["b"], []]
    assert list(ranked) == [2, 3]
    assert list(drawn[2].account_values) == ["b"]


def steady_and_lucky_wallets(*, days: int) -> CopyBook:
    """Half the wallets earn a little every day; the higher scored half swings and loses."""

    book = empty_book(days=days)
    for day in range(days):
        scores = {}
        for number in range(20):
            steady, wallet = number < 10, f"w{number}"
            size = 1 + number / 10
            swing = 60.0 if (day + number) % 2 else -80.0
            profit = (9.0 + (day + number) % 3) * size if steady else swing * size
            add_copy(book, wallet, day, (profit, 2_000.0, 0.0))
            scores[wallet] = 60.0 if steady else 90.0
        if day >= 20:
            score_wallets(book, day, scores)
    return book


def test_the_candidate_finds_the_steady_wallets_the_score_misses() -> None:
    book = steady_and_lucky_wallets(days=50)
    rules = ReplayRules(sources=5, retain_rank=6, cost_bps=0)

    report = compare_rankings(book, rules, first_day=0, portfolios=20, seed=1)
    again = compare_rankings(book, rules, first_day=0, portfolios=20, seed=1)

    assert (report.first_day, report.last_day, report.wallets) == (21, 49, 20)
    copied = report.as_copied
    # The week after each of the last six days has not ended.
    assert (report.days, report.judged_days) == (29, 23)
    assert copied.candidate.correlation is not None and copied.candidate.correlation > 0.5
    assert copied.score.correlation is not None and copied.score.correlation < 0
    assert copied.candidate.beaten == 1.0
    assert copied.candidate.total > 0 > copied.score.total
    # The benchmark stood still.
    assert report.without_market == copied
    assert report == again
    assert report.verdict is Verdict.SEEN_DAYS


def comparison(
    *,
    first_day: date = date(2026, 12, 23),
    judged_days: int = REQUIRED_DAYS,
    neutral_days: int = REQUIRED_DAYS,
    total: float = 0.05,
    beaten: float = 0.95,
    neutral_beaten: float = 0.95,
    neutral_t: float | None = 2.5,
) -> RankingComparison:
    score = RankingView(judged_days=0, correlation=None, correlation_t=None, total=-0.1, beaten=0.4)
    copied = RankingView(
        judged_days=judged_days, correlation=0.1, correlation_t=1.0, total=total, beaten=beaten
    )
    neutral = RankingView(
        judged_days=neutral_days,
        correlation=0.1,
        correlation_t=neutral_t,
        total=0,
        beaten=neutral_beaten,
    )
    first = day_number(first_day)
    return RankingComparison(
        first_day=first,
        last_day=first + 99,
        lag_ms=2500,
        cost_bps=6.5,
        sources=10,
        portfolios=300,
        wallets=80,
        benchmark_return=None,
        as_copied=MarketView(random_mean=-0.1, score=score, candidate=copied),
        without_market=MarketView(random_mean=-0.05, score=score, candidate=neutral),
    )


def test_the_candidate_is_judged_only_on_enough_new_days() -> None:
    assert comparison().verdict is Verdict.HOLDS
    # A hundred days of history do not help when too few of them could be judged.
    assert comparison(judged_days=REQUIRED_DAYS - 1).verdict is Verdict.TOO_EARLY
    assert comparison(neutral_days=REQUIRED_DAYS - 1).verdict is Verdict.TOO_EARLY
    assert comparison(first_day=date(2026, 12, 22)).verdict is Verdict.SEEN_DAYS


@pytest.mark.parametrize(
    "failing",
    [
        {"total": -0.01},
        {"beaten": 0.89},
        {"neutral_beaten": 0.89},
        {"neutral_t": 1.9},
        {"neutral_t": None},
    ],
)
def test_the_candidate_needs_every_condition(failing: dict) -> None:
    assert comparison(**failing).verdict is Verdict.DOES_NOT_HOLD


def test_rankings_need_days_wallets_and_random_picks() -> None:
    book = steady_and_lucky_wallets(days=30)

    with pytest.raises(ValueError, match="ends 1970-01-30"):
        compare_rankings(book, FREE, first_day=30, portfolios=1, seed=1)
    book.benchmark_days.remove(24)
    with pytest.raises(ValueError, match="no BTC price on 1970-01-25"):
        compare_rankings(book, FREE, first_day=25, portfolios=1, seed=1)
    book.benchmark_days.add(24)
    with pytest.raises(ValueError, match="random portfolio"):
        compare_rankings(book, FREE, first_day=0, portfolios=0, seed=1)
    book.positions.clear()
    with pytest.raises(ValueError, match="closed copies"):
        compare_rankings(book, FREE, first_day=0, portfolios=1, seed=1)


def test_the_ranking_report_says_what_it_can_be_used_for() -> None:
    assert "No test: the candidate was chosen on days up to 2026-12-22" in cli.format_ranking(
        comparison(first_day=date(2026, 12, 1))
    )
    early = cli.format_ranking(comparison(judged_days=10))
    assert "Too early: 10 of 50 days have a later result" in early
    assert "2026-12-23 to 2027-04-01" in early
    assert "The candidate holds" in cli.format_ranking(comparison())
    assert "does not hold" in cli.format_ranking(comparison(total=-0.1))

    payload = json.loads(json.dumps(cli.ranking_json(comparison()), allow_nan=False))
    assert payload["first_day"] == "2026-12-23"
    assert (payload["verdict"], payload["judged_days"]) == ("holds", 50)
    assert payload["without_market"]["candidate"]["correlation_t"] == 2.5


def test_the_ranking_command_starts_on_the_first_new_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "ranking.json"
    args = cli.parse_args(["ranking", "--input", "x", "--portfolios", "2", "--json", str(output)])
    assert args.first_day == date(2026, 12, 23)

    book = steady_and_lucky_wallets(days=40)
    monkeypatch.setattr(cli, "load_book", lambda *_: book)
    assert cli.ranking(args) == 2
    assert "before the first day to judge" in capsys.readouterr().err

    args.first_day = date(1970, 1, 1)
    assert cli.ranking(args) == 0
    assert "20 wallets a day, 2 random portfolios" in capsys.readouterr().out
    assert json.loads(output.read_text(encoding="utf-8"))["verdict"] == "seen_days"
