"""What became of each source fill part: copied, missed, blocked, or nothing to copy."""

from decimal import Decimal

import pytest

from app.core.config import Settings
from app.services import copy_decision, trading_core
from app.services.copy_outcomes import (
    BLOCKED_SKIP_REASONS,
    FOLLOWING_STOPPED_SKIP_REASONS,
    MISSED_SKIP_REASONS,
    NOTHING_TO_COPY_SKIP_REASONS,
    copy_intent,
    is_known_skip_reason,
    planned_copy_action,
    skip_outcome,
)
from app.services.copy_risk_rules import AccountLossState, account_loss_breach
from app.services.paper_trading_service import (
    PAPER_CLOSE_AGGREGATED_REASON,
    PAPER_DECISION_REASONS,
    RETRIABLE_EXIT_SKIP_REASONS,
)

# Reasons paper stores without a constant: account and risk checks, shared
# markets, the order book, source state, and the entry sizing in trading_core;
# its exposure cap reasons are constants, read below.
LITERAL_PAPER_SKIP_REASONS = {
    "paper_account_disabled",
    "paper_account_exit_only",
    "source_loss_limit",
    "paper_market_held_on_opposite_side",
    "paper_shared_market_requires_cross",
    "paper_market_reserved_by_other_source",
    "source_leverage_invalid",
    "source_leverage_missing",
    "source_margin_mode_missing",
    "paper_ioc_unfilled",
    "invalid_price",
    "unsupported_source_fill_direction",
    "source_account_state_missing",
    "sizing_inputs_unavailable",
    "target_position_reached",
    "below_min_order_notional",
}


def paper_loss_limit_reasons() -> set[str]:
    # Paper stores a tripped account loss limit as paper_<rule>.
    limit = Decimal("0.1")
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        live_trading_max_daily_loss_pct=limit,
        live_trading_max_weekly_loss_pct=limit,
        live_trading_max_drawdown_pct=limit,
    )
    zero = Decimal("0")
    states = [
        AccountLossState(daily_loss_pct=limit, weekly_loss_pct=zero, drawdown_pct=zero),
        AccountLossState(daily_loss_pct=zero, weekly_loss_pct=limit, drawdown_pct=zero),
        AccountLossState(daily_loss_pct=zero, weekly_loss_pct=zero, drawdown_pct=limit),
    ]
    reasons = set()
    for state in states:
        breach = account_loss_breach(state, settings=settings)
        assert breach is not None
        reasons.add(f"paper_{breach.rule}")
    return reasons


def stored_paper_skip_reasons() -> set[str]:
    # Every text constant of the shared decision module is a decision reason.
    decision_reasons = {
        value
        for name, value in vars(copy_decision).items()
        if name.isupper() and isinstance(value, str)
    }
    # Engine-neutral reasons are stored under the paper name where one exists.
    stored = {PAPER_DECISION_REASONS.get(reason, reason) for reason in decision_reasons}
    cap_reasons = {
        value for name, value in vars(trading_core).items() if name.endswith("_CAP_REACHED")
    }
    return (
        stored
        | cap_reasons
        | set(RETRIABLE_EXIT_SKIP_REASONS)
        | {PAPER_CLOSE_AGGREGATED_REASON}
        | LITERAL_PAPER_SKIP_REASONS
        | paper_loss_limit_reasons()
    )


def test_every_reason_paper_stores_has_an_outcome() -> None:
    unknown = sorted(
        reason for reason in stored_paper_skip_reasons() if not is_known_skip_reason(reason)
    )

    assert unknown == []


def test_each_reason_has_exactly_one_outcome() -> None:
    assert MISSED_SKIP_REASONS.isdisjoint(BLOCKED_SKIP_REASONS)
    assert MISSED_SKIP_REASONS.isdisjoint(NOTHING_TO_COPY_SKIP_REASONS)
    assert BLOCKED_SKIP_REASONS.isdisjoint(NOTHING_TO_COPY_SKIP_REASONS)
    assert FOLLOWING_STOPPED_SKIP_REASONS <= BLOCKED_SKIP_REASONS


@pytest.mark.parametrize(
    ("reason", "outcome"),
    [
        ("source_fill_too_old", "missed"),
        ("price_drift_too_high", "missed"),
        ("paper_ioc_unfilled", "missed"),
        ("paper_book_unavailable", "missed"),
        ("flip_close_pending", "blocked"),
        ("manual_close_pending", "blocked"),
        ("preexisting_source_position", "blocked"),
        ("source_exposure_cap_reached", "blocked"),
        ("net_exposure_cap_reached", "blocked"),
        ("coin_exposure_cap_reached", "blocked"),
        ("retained_source_new_position_blocked", "blocked"),
        ("no_matching_paper_position", "nothing_to_copy"),
        ("close_aggregated", "nothing_to_copy"),
    ],
)
def test_skip_outcomes(reason: str, outcome: str) -> None:
    assert skip_outcome(reason) == outcome


def test_an_unknown_reason_counts_as_missed() -> None:
    assert skip_outcome("a_reason_from_a_newer_engine") == "missed"
    assert skip_outcome(None) == "missed"
    assert not is_known_skip_reason("a_reason_from_a_newer_engine")


@pytest.mark.parametrize(
    ("action", "planned_action", "intent"),
    [
        ("open", "open", "entry"),
        ("add", "open", "entry"),
        ("flip_open", "flip_open", "entry"),
        ("reduce", "close", "exit"),
        ("close", "close", "exit"),
        ("flip_close", "flip_close", "exit"),
        ("skip", "open", "entry"),
        ("skip", "flip_open", "entry"),
        ("skip", "close", "exit"),
        ("skip", "flip_close", "exit"),
        ("skip", None, "unknown"),
        # Rows from before plans were stored still count by what paper did.
        ("open", None, "entry"),
        ("close", None, "exit"),
    ],
)
def test_copy_intent(action: str, planned_action: str | None, intent: str) -> None:
    assert copy_intent(action=action, planned_action=planned_action) == intent


def test_only_planned_parts_keep_a_plan() -> None:
    assert planned_copy_action("open") == "open"
    assert planned_copy_action("flip_close") == "flip_close"
    # The part paper records for a source fill it could not plan.
    assert planned_copy_action("skip") is None
