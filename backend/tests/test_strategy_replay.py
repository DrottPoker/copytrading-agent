"""Rules replayed on hand-made copies, and the report the command line prints."""

import json
from pathlib import Path

import pytest

from app.cli import strategy_replay as cli
from app.core.config import Settings
from app.services.replay_copies import CopiedPosition, CopyBook
from app.services.replay_history import DAY_MS, ScoreSnapshot
from app.services.strategy_replay import (
    ReplayResult,
    ReplayRules,
    compare_rules,
    replay_portfolio,
    select_sources,
)

ACCOUNT_VALUE = 10_000.0
ONE_SOURCE = ReplayRules(sources=1, retain_rank=1, cost_bps=0)


def book_of(
    scores: dict[int, dict[str, float]],
    copies: dict[str, list[tuple[int, list[tuple[float, float, float]]]]],
    *,
    holds: dict[str, float] | None = None,
) -> CopyBook:
    """Copies as wallet -> (first day, daily (gross, turnover, exposure) rows)."""

    last_day = max(
        [max(scores) + 1]
        + [first + len(rows) - 1 for items in copies.values() for first, rows in items]
    )
    book = CopyBook(
        first_day=0, last_day=last_day, lag_ms=0, benchmark=[100.0] * last_day + [150.0]
    )
    for day, by_wallet in scores.items():
        book.snapshots[day] = [
            ScoreSnapshot(
                wallet=wallet, ranks=(score, 0, 0, 100 - score, 0, 0), account_value=10_000
            )
            for wallet, score in by_wallet.items()
        ]
        for wallet in by_wallet:
            book.hold_hours[(wallet, day + 1)] = (holds or {}).get(wallet, 24.0)
    for wallet, items in copies.items():
        for first_day, rows in items:
            book.positions.append(
                CopiedPosition(
                    wallet=wallet,
                    coin="BTC",
                    side=1,
                    opened_ms=first_day * DAY_MS,
                    ended_ms=(first_day + len(rows)) * DAY_MS,
                    source_closed=True,
                    entry_notional=rows[0][1],
                    peak_notional=max(exposure for _, _, exposure in rows),
                    first_day=first_day,
                    first_row=len(book.gross),
                    rows=len(rows),
                )
            )
            for gross, turnover, exposure in rows:
                book.gross.append(gross)
                book.turnover.append(turnover)
                book.exposure.append(exposure)
                book.entered.append(turnover)
    return book


def replay(book: CopyBook, rules: ReplayRules) -> ReplayResult:
    return replay_portfolio(book, rules, select_sources(book, rules))


def test_a_day_is_selected_from_the_scores_of_the_day_before() -> None:
    book = book_of(
        {0: {"a": 90, "b": 60}, 1: {"a": 60, "b": 90}, 2: {"a": 95, "b": 70}},
        {"a": [(3, [(1.0, 1.0, 0.0)])]},
    )

    days = select_sources(book, ONE_SOURCE)

    assert {day: list(sources.account_values) for day, sources in days.items()} == {
        1: ["a"],
        2: ["b"],
        3: ["a"],
    }


def test_a_copied_source_keeps_its_place_up_to_the_retain_rank() -> None:
    scores = {0: {"a": 90, "b": 80, "c": 70}, 1: {"a": 71, "b": 80, "c": 90}}
    book = book_of(scores, {"a": [(2, [(1.0, 1.0, 0.0)])]})

    kept = select_sources(book, ReplayRules(sources=1, retain_rank=3))
    replaced = select_sources(book, ReplayRules(sources=1, retain_rank=2))

    assert list(kept[2].account_values) == ["a"]
    assert list(replaced[2].account_values) == ["c"]


def test_wallets_without_enough_score_or_money_are_never_sources() -> None:
    book = book_of({0: {"a": 49, "b": 80}}, {"a": [(1, [(1.0, 1.0, 0.0)])]})
    book.snapshots[0][1] = ScoreSnapshot(wallet="b", ranks=(80.0,) * 6, account_value=999.0)

    assert select_sources(book, ONE_SOURCE)[1].account_values == {}


def test_profit_and_costs_count_by_the_share_of_the_source_account() -> None:
    book = book_of(
        {0: {"a": 90}}, {"a": [(1, [(500.0, 10_000.0, 10_000.0), (100.0, 10_000.0, 0)])]}
    )

    result = replay(book, ReplayRules(sources=2, retain_rank=2, cost_bps=10))

    # Half the balance copies at the source's own scale: 1 x 5%, less 0.1% of the turnover.
    assert result.days == [pytest.approx(0.5 * (0.05 - 0.001)), pytest.approx(0.5 * (0.01 - 0.001))]
    assert result.cost == pytest.approx(0.001)
    assert result.average_exposure == pytest.approx(0.25)
    assert result.by_source == {"a": pytest.approx(0.029)}


def test_a_large_copy_is_scaled_down_to_the_exposure_cap() -> None:
    book = book_of({0: {"a": 90}}, {"a": [(1, [(600.0, 60_000.0, 60_000.0)])]})

    assert replay(book, ONE_SOURCE).total == pytest.approx(0.03)


def test_copies_of_a_dropped_source_close_at_the_end_of_the_chosen_day() -> None:
    carried = [(100.0, 1_000.0, 1_000.0), (-50.0, 0.0, 950.0), (-70.0, 0.0, 880.0), (-80.0, 800, 0)]
    book = book_of({0: {"a": 90}, 1: {"a": 40}, 2: {"a": 40}, 3: {"a": 40}}, {"a": [(1, carried)]})

    def days(close_dropped_days: int | None) -> list[float]:
        rules = ReplayRules(
            sources=1, retain_rank=1, cost_bps=100, close_dropped_days=close_dropped_days
        )
        return [round(day * ACCOUNT_VALUE, 6) for day in replay(book, rules).days]

    # The exit pays 1% of the value it sells at the end of the day.
    assert days(None) == [90.0, -50.0, -70.0, -88.0]
    assert days(1) == [90.0, -59.5, 0.0, 0.0]
    assert days(2) == [90.0, -50.0, -78.8, 0.0]


def test_a_source_that_returns_in_time_keeps_its_copies() -> None:
    carried = [(1.0, 1_000.0, 1_000.0)] + [(1.0, 0.0, 1_000.0)] * 3
    book = book_of({0: {"a": 90}, 1: {"a": 40}, 2: {"a": 90}}, {"a": [(1, carried)]})

    result = replay(book, ReplayRules(sources=1, retain_rank=1, cost_bps=0, close_dropped_days=2))

    assert result.total * ACCOUNT_VALUE == pytest.approx(4.0)


def test_a_quick_source_is_skipped_or_replaced() -> None:
    book = book_of(
        {0: {"quick": 90, "slow": 60}},
        {"quick": [(1, [(100.0, 1.0, 0.0)])], "slow": [(1, [(10.0, 1.0, 0.0)])]},
        holds={"quick": 0.5, "slow": 1.0},
    )

    def total(**rules: object) -> float:
        changed = ReplayRules(sources=1, retain_rank=1, cost_bps=0, **rules)  # type: ignore[arg-type]
        return replay(book, changed).total * ACCOUNT_VALUE

    assert total() == pytest.approx(100.0)
    assert total(min_hold_hours=1) == 0
    assert total(min_hold_hours=1, replace_quick=True) == pytest.approx(10.0)


def test_another_score_can_rank_the_sources() -> None:
    book = book_of({0: {"a": 90, "b": 60}}, {"a": [(1, [(1.0, 1.0, 0.0)])]})

    selected = select_sources(book, ReplayRules(rank="risk", sources=1, retain_rank=1))

    assert list(selected[1].account_values) == ["b"]


def test_a_result_describes_its_path_and_its_sources() -> None:
    result = ReplayResult(
        days=[0.02, -0.03, -0.01, 0.05] + [0.01] * 10,
        by_source={"a": 0.10, "b": 0.06, "c": -0.03},
        turnover=1.0,
        cost=0.0,
        average_exposure=0.0,
        copies=3,
    )

    assert result.halves == (pytest.approx(0.06), pytest.approx(0.07))
    assert result.max_drawdown == pytest.approx(0.04)
    assert result.weekly_t == pytest.approx(13.0)
    assert result.without_best(1) == pytest.approx(0.03)
    assert result.without_best(3) == pytest.approx(-0.03)
    interval = result.source_interval(seed=1)
    assert interval is not None
    assert interval[0] < 0 < interval[1]
    assert interval == result.source_interval(seed=1)


def test_random_portfolios_meet_both_rules_with_the_same_sources() -> None:
    wallets = [f"w{number}" for number in range(30)]
    book = book_of(
        {day: dict.fromkeys(wallets, 60.0) for day in range(10)},
        {
            wallet: [(1, [(5.0, 1_000.0, 1_000.0)] + [(-10.0, 0.0, 900.0)] * 9)]
            for wallet in wallets
        },
    )
    rules = ReplayRules(cost_bps=0, close_dropped_days=1)

    report = compare_rules(book, rules, base_rules=ReplayRules(cost_bps=0), portfolios=5, seed=3)
    again = compare_rules(book, rules, base_rules=ReplayRules(cost_bps=0), portfolios=5, seed=3)

    # Picks change once, in week two, and leaving the losing copies then is better.
    assert report.random_better == 1.0
    assert report.random_base == again.random_base
    assert report.benchmark_return == pytest.approx(0.5)


@pytest.mark.parametrize(
    "rules",
    [
        {"rank": "luck"},
        {"sources": 0},
        {"sources": 20},
        {"close_dropped_days": 0},
        {"cost_bps": -1},
        {"exposure_cap": 0},
    ],
)
def test_impossible_rules_are_refused(rules: dict) -> None:
    with pytest.raises(ValueError):
        ReplayRules(**rules)


def test_the_command_starts_from_the_live_settings() -> None:
    settings = Settings(
        _env_file=None, trading_copy_top_wallet_count=8, trading_copy_source_retain_rank=9
    )
    base = cli.live_rules(settings, cost_bps=5)
    same = cli.changed_rules(base, cli.parse_args(["run", "--input", "x"]))
    more = cli.changed_rules(
        base, cli.parse_args(["run", "--input", "x", "--sources", "20", "--min-hold-hours", "1"])
    )

    assert (base.sources, base.retain_rank, base.cost_bps) == (8, 9, 5)
    assert same == base
    assert (more.sources, more.retain_rank, more.min_hold_hours) == (20, 24, 1.0)


def test_the_report_names_the_change_and_its_limits(tmp_path: Path) -> None:
    book = book_of(
        {day: {"a": 90.0, "b": 80.0} for day in range(8)},
        {"a": [(1, [(100.0, 1_000.0, 0.0)])], "b": [(2, [(-50.0, 1_000.0, 0.0)])]},
        holds={"b": 0.1},
    )
    report = compare_rules(
        book, ReplayRules(min_hold_hours=1), base_rules=ReplayRules(), portfolios=2, seed=1
    )

    printed = cli.format_report(report, seed=1)

    assert "Changed: min_hold_hours=1" in printed
    assert "1970-01-02 to 1970-01-09" in printed
    assert "8 h to 72 h" in printed
    assert "under 1 min" in printed
    assert "Left out: funding" in printed
    payload = json.loads(json.dumps(cli.report_json(report), allow_nan=False))
    assert payload["first_day"] == "1970-01-02"
    assert payload["changed"]["total"] > payload["base"]["total"]


def test_a_missing_or_broken_file_is_a_clear_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.run(cli.parse_args(["run", "--input", str(tmp_path / "none.gz")])) == 2
    broken = tmp_path / "broken.gz"
    broken.write_bytes(b"not gzip")
    assert cli.run(cli.parse_args(["run", "--input", str(broken)])) == 2
    assert "gzip" in capsys.readouterr().err
