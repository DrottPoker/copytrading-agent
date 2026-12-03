"""Paper analytics of one account and period: copy outcomes, capture, and results."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.db.models import PaperPosition, PaperTradingAccount
from app.services.analytics_service import current_drawdown_level
from app.services.paper_analytics_service import (
    analytics_period_since,
    build_paper_results,
    copying_read,
    skip_reason_reads,
    source_reads,
    tally_copy_outcomes,
)
from app.services.paper_performance_service import PaperRoundTrip

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
RESET_AT = NOW - timedelta(days=5)
SOURCE_A = "0x" + "a" * 40
SOURCE_B = "0x" + "b" * 40
SOURCE_C = "0x" + "c" * 40


def account(**overrides: Any) -> PaperTradingAccount:
    values: dict[str, Any] = {
        "key": "paper",
        "label": "Paper",
        "starting_balance_usd": Decimal("1000"),
        "cash_balance_usd": Decimal("1000"),
        "equity_usd": Decimal("1000"),
        "balance_reset_at": RESET_AT,
        "policy_started_at": NOW - timedelta(days=2),
    }
    values.update(overrides)
    return PaperTradingAccount(**values)


def test_periods_stay_inside_the_last_reset() -> None:
    paper = account()

    assert analytics_period_since(paper, "reset", now=NOW) == RESET_AT
    assert analytics_period_since(paper, "policy", now=NOW) == NOW - timedelta(days=2)
    assert analytics_period_since(paper, "7d", now=NOW) == RESET_AT
    assert analytics_period_since(paper, "30d", now=NOW) == RESET_AT
    assert analytics_period_since(paper, "all", now=NOW) is None


def test_periods_without_a_reset_or_policy() -> None:
    paper = account(balance_reset_at=None, policy_started_at=None)

    assert analytics_period_since(paper, "reset", now=NOW) is None
    assert analytics_period_since(paper, "policy", now=NOW) is None
    assert analytics_period_since(paper, "7d", now=NOW) == NOW - timedelta(days=7)


def test_a_policy_from_before_the_reset_starts_at_the_reset() -> None:
    paper = account(policy_started_at=RESET_AT - timedelta(days=1))

    assert analytics_period_since(paper, "policy", now=NOW) == RESET_AT


def outcome_row(
    action: str,
    planned_action: str | None,
    *,
    count: int = 1,
    reason: str | None = None,
    source: str = SOURCE_A,
    origin: str = "source",
    minutes: int = 0,
) -> dict[str, Any]:
    return {
        "source_wallet": source,
        "origin": origin,
        "action": action,
        "planned_action": planned_action,
        "skipped_reason": reason,
        "fill_count": count,
        "last_filled_at": NOW - timedelta(minutes=minutes),
    }


def sample_outcomes() -> list[dict[str, Any]]:
    return [
        outcome_row("open", "open", count=6),
        outcome_row("add", "open", count=2),
        outcome_row("skip", "open", count=2, reason="source_fill_too_old"),
        outcome_row("skip", "open", count=1, reason="a_reason_from_a_newer_engine"),
        outcome_row("skip", "open", count=3, reason="preexisting_source_position"),
        outcome_row("skip", "open", count=1, reason="target_position_reached"),
        outcome_row("close", "close", count=5),
        outcome_row("skip", "close", count=4, reason="no_matching_paper_position"),
        outcome_row("skip", "flip_close", count=1, reason="execution_price_unavailable"),
        outcome_row("skip", None, count=2, reason="unsupported_source_fill_direction"),
        outcome_row("close", "close", count=1, origin="recovery"),
        outcome_row("close", "close", count=1, origin="manual"),
        outcome_row("close", "close", count=2, origin="time_limit"),
        outcome_row("open", "open", count=4, source=SOURCE_B, minutes=30),
        outcome_row(
            "skip", "open", count=4, source=SOURCE_B, reason="paper_ioc_unfilled", minutes=45
        ),
    ]


def test_skips_count_as_missed_blocked_or_nothing_to_copy_by_entry_and_exit() -> None:
    outcomes = tally_copy_outcomes(sample_outcomes())

    entries = outcomes.entries
    assert (entries.copied, entries.missed, entries.blocked, entries.nothing_to_copy) == (
        12,
        7,
        3,
        1,
    )
    exits = outcomes.exits
    assert (exits.copied, exits.missed, exits.blocked, exits.nothing_to_copy) == (5, 1, 0, 4)
    assert outcomes.recovery_close_count == 1
    assert outcomes.manual_close_count == 1
    # A paper experiment's time limit closes answer no source exit.
    assert outcomes.time_limit_close_count == 2
    assert outcomes.unknown_skip_count == 2
    assert outcomes.unclassified_skip_count == 1
    assert outcomes.source_entries[SOURCE_B].missed == 4
    assert outcomes.source_last_fill_at[SOURCE_B] == NOW - timedelta(minutes=30)


def test_missed_entries_are_measured_against_the_entries_the_rules_let_through() -> None:
    capture = {SOURCE_A: (8, 6), SOURCE_B: (4, 2)}

    copying = copying_read(tally_copy_outcomes(sample_outcomes()), capture)

    # 7 missed out of 12 copied and 7 missed; blocked entries are not misses.
    assert copying.missed_entry_rate_pct == Decimal(7) / Decimal(19)
    assert copying.followed_trade_count == 12
    assert copying.captured_trade_count == 8
    assert copying.capture_rate_pct == Decimal(8) / Decimal(12)


def test_skip_reasons_list_misses_first_and_name_their_entry_or_exit() -> None:
    rows = skip_reason_reads(tally_copy_outcomes(sample_outcomes()))

    assert [(row.reason, row.intent, row.outcome) for row in rows[:4]] == [
        ("paper_ioc_unfilled", "entry", "missed"),
        ("source_fill_too_old", "entry", "missed"),
        ("a_reason_from_a_newer_engine", "entry", "missed"),
        ("execution_price_unavailable", "exit", "missed"),
    ]
    unknown_reason = next(row for row in rows if row.reason == "a_reason_from_a_newer_engine")
    assert unknown_reason.known is False
    assert sum(row.count for row in rows) == 18
    assert rows[-1].outcome == "nothing_to_copy"


def trip(source: str, side: str, net: str, *, minutes: int = 0) -> PaperRoundTrip:
    closed_at = NOW - timedelta(minutes=minutes)
    return PaperRoundTrip(
        end_fill_id=f"{source}-{side}-{net}-{minutes}",
        account_key="paper",
        source_wallet=source,
        source_fill_id="fill",
        coin="BTC",
        side=side,
        close_type="close",
        opened_at=closed_at - timedelta(hours=1),
        closed_at=closed_at,
        entry_size=Decimal("1"),
        entry_notional_usd=Decimal("100"),
        exit_size=Decimal("1"),
        exit_notional_usd=Decimal("100"),
        fee_usd=Decimal("0"),
        funding_usd=Decimal("0"),
        realized_pnl_usd=Decimal(net),
        leverage=Decimal("5"),
        margin_usd=Decimal("20"),
        open_fill_count=1,
        close_fill_count=1,
        created_at=closed_at,
    )


def open_position(source: str, *, coin: str, side: str = "long") -> PaperPosition:
    return PaperPosition(
        account_key="paper",
        source_wallet=source,
        coin=coin,
        side=side,
        size=Decimal("2"),
        entry_price=Decimal("100"),
        notional_usd=Decimal("200"),
        leverage=Decimal("5"),
        margin_usd=Decimal("40"),
        realized_pnl_usd=Decimal("5"),
        fee_usd=Decimal("1"),
        funding_usd=Decimal("-2"),
        opened_at=NOW - timedelta(hours=3),
    )


def sample_trips() -> list[PaperRoundTrip]:
    return [
        trip(SOURCE_A, "long", "300"),
        trip(SOURCE_A, "short", "-20"),
        trip(SOURCE_B, "long", "-50"),
        trip(SOURCE_B, "long", "10"),
        trip(SOURCE_C, "short", "-30"),
    ]


def test_results_show_how_much_rests_on_the_best_source() -> None:
    results, by_source = build_paper_results(
        sample_trips(),
        [],
        mark_prices={},
        source_labels={SOURCE_A: "Best"},
    )

    assert results.closed_trade_count == 5
    assert results.closed_net_pnl_usd == Decimal("210")
    assert results.gross_profit_usd == Decimal("310")
    assert results.gross_loss_usd == Decimal("100")
    assert results.worst_trade_usd == Decimal("-50")
    assert (results.long_trade_count, results.long_net_pnl_usd) == (3, Decimal("260"))
    assert (results.short_trade_count, results.short_net_pnl_usd) == (2, Decimal("-50"))
    assert results.source_count == 3
    assert results.profitable_source_count == 1
    assert results.best_source_wallet == SOURCE_A
    assert results.best_source_label == "Best"
    assert results.best_source_net_pnl_usd == Decimal("280")
    assert results.net_without_best_source_usd == Decimal("-70")
    # Per source: 280, -40, -30.
    assert results.median_source_net_pnl_usd == Decimal("-30")
    # Without open positions the values with open positions are the closed ones.
    assert results.open_net_pnl_usd == Decimal("0")
    assert results.gross_loss_with_open_usd == Decimal("100")
    assert results.worst_trade_with_open_usd == Decimal("-50")
    assert by_source[SOURCE_B].closed_net_pnl_usd == Decimal("-40")
    assert by_source[SOURCE_B].open_net_pnl_usd is None


def test_open_positions_count_at_their_mark() -> None:
    positions = [
        open_position(SOURCE_B, coin="ETH"),
        open_position(SOURCE_C, coin="SOL", side="short"),
    ]

    results, by_source = build_paper_results(
        sample_trips(),
        positions,
        mark_prices={"ETH": Decimal("90"), "SOL": Decimal("80")},
        source_labels={},
    )

    # ETH long: 5 - 1 - 2 + (90 - 100) * 2 = -18. SOL short: 2 + (100 - 80) * 2 = 42.
    assert results.open_position_count == 2
    assert results.unpriced_open_position_count == 0
    assert results.open_net_pnl_usd == Decimal("24")
    assert results.gross_profit_with_open_usd == Decimal("352")
    assert results.gross_loss_with_open_usd == Decimal("118")
    assert results.worst_trade_with_open_usd == Decimal("-50")
    assert by_source[SOURCE_B].open_net_pnl_usd == Decimal("-18")
    assert by_source[SOURCE_B].open_margin_usd == Decimal("40")


def test_an_open_position_without_a_price_leaves_the_open_values_unknown() -> None:
    results, by_source = build_paper_results(
        sample_trips(),
        [open_position(SOURCE_B, coin="ETH"), open_position(SOURCE_C, coin="SOL")],
        mark_prices={"SOL": Decimal("150")},
        source_labels={},
    )

    assert results.unpriced_open_position_count == 1
    assert results.open_net_pnl_usd is None
    assert results.gross_profit_with_open_usd is None
    assert results.worst_trade_with_open_usd is None
    assert by_source[SOURCE_B].open_net_pnl_usd is None
    assert by_source[SOURCE_C].open_net_pnl_usd == Decimal("102")


def test_no_closed_trades_leaves_the_dependence_unknown() -> None:
    results, _ = build_paper_results([], [], mark_prices={}, source_labels={})

    assert results.best_source_wallet is None
    assert results.net_without_best_source_usd is None
    assert results.median_source_net_pnl_usd is None
    assert results.worst_trade_usd is None
    assert results.worst_trade_with_open_usd is None


def test_source_rows_join_outcomes_capture_and_results() -> None:
    outcomes = tally_copy_outcomes(sample_outcomes())
    _, by_source = build_paper_results(
        sample_trips(),
        [open_position(SOURCE_B, coin="ETH")],
        mark_prices={"ETH": Decimal("100")},
        source_labels={},
    )

    rows = source_reads(
        outcomes,
        {SOURCE_A: (8, 6), SOURCE_B: (4, 2)},
        by_source,
        source_labels={SOURCE_A: "Source A"},
    )

    assert [row.source_wallet for row in rows] == [SOURCE_A, SOURCE_B, SOURCE_C]
    source_a = rows[0]
    assert source_a.source_label == "Source A"
    assert (source_a.copied_entry_count, source_a.missed_entry_count) == (8, 3)
    assert source_a.blocked_entry_count == 3
    assert source_a.capture_rate_pct == Decimal("0.75")
    assert source_a.closed_net_pnl_usd == Decimal("280")
    source_b = rows[1]
    assert source_b.open_position_count == 1
    assert source_b.open_net_pnl_usd == Decimal("2")
    source_c = rows[2]
    assert source_c.followed_trade_count == 0
    assert source_c.capture_rate_pct is None
    assert source_c.last_fill_at is None


@pytest.mark.parametrize(
    ("status", "drawdown", "level"),
    [
        ("ok", "0.01", "low"),
        ("ok", "0.05", "penalized"),
        ("ok", "0.249", "penalized"),
        ("ok", "0.506", "capped"),
        ("ok", None, "unavailable"),
        ("unavailable", None, "unavailable"),
        ("zero_equity", None, "zero_equity"),
        ("disabled", None, "disabled"),
    ],
)
def test_drawdown_level_follows_the_scoring_thresholds(
    status: str,
    drawdown: str | None,
    level: str,
) -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        scoring_current_drawdown_penalty_start_ratio=Decimal("0.05"),
        scoring_current_drawdown_score_cap_start_ratio=Decimal("0.25"),
    )

    assert (
        current_drawdown_level(
            status,
            Decimal(drawdown) if drawdown is not None else None,
            settings=settings,
        )
        == level
    )
