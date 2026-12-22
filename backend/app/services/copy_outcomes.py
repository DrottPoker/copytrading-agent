"""What became of each source fill part the paper engine saw.

Every part is an entry or an exit, and paper copied it, missed it, a copy rule
blocked it, or it asked for nothing. Counted that way, skips stop hiding
failures: closing a position paper never held is not a missed trade, while an
entry seen too late is.

The reason names are the ones paper stores on its skip rows.
"""

from typing import Literal

CopyIntent = Literal["entry", "exit", "unknown"]
SkipOutcome = Literal["missed", "blocked", "nothing_to_copy"]

ENTRY_PLANNED_ACTIONS = frozenset({"open", "flip_open"})
EXIT_PLANNED_ACTIONS = frozenset({"close", "flip_close"})
PLANNED_ACTIONS = ENTRY_PLANNED_ACTIONS | EXIT_PLANNED_ACTIONS
ENTRY_FILL_ACTIONS = frozenset({"open", "add", "flip_open"})
EXIT_FILL_ACTIONS = frozenset({"reduce", "close", "flip_close"})

# Paper closes that answer no source fill: by hand, by recovery once the
# source was seen flat, which means the source's own exit was not copied, and
# by an experiment's time limit for sources that turned reduce only.
MANUAL_CLOSE_FILL_ID_PREFIX = "manual-close:"
RECOVERY_CLOSE_FILL_ID_PREFIX = "reconcile-close:"
TIME_LIMIT_CLOSE_FILL_ID_PREFIX = "time-limit:"

# The engine wanted the trade but could not take it: the fill came late or
# without the data to size it, the price was unusable or had run away, or the
# book could not fill the order.
MISSED_SKIP_REASONS = frozenset(
    {
        "source_fill_first_observation_missing",
        "source_fill_too_old",
        "decision_deadline_exceeded",
        "price_drift_too_high",
        "invalid_price",
        "invalid_order_precision",
        "execution_price_unavailable",
        "paper_ioc_unfilled",
        "paper_book_unavailable",
        "paper_valuation_unavailable",
        "source_position_unknown",
        "source_lifecycle_unknown",
        "missing_source_start_position",
        "sizing_inputs_unavailable",
        "source_perp_equity_zero",
        "source_perp_equity_missing",
        "source_unified_equity_unavailable",
        "source_account_state_missing",
        "source_account_state_fetch_failed",
        "source_account_margin_summary_missing",
        "source_account_mode_unavailable",
        "source_market_metadata_unavailable",
        "source_leverage_missing",
        "source_margin_mode_missing",
        "source_leverage_invalid",
    }
)

# The account was not taking new trades from the source at all: the source is
# retained or stopped, or the account is off or stopped by a loss limit.
FOLLOWING_STOPPED_SKIP_REASONS = frozenset(
    {
        "retained_source_new_position_blocked",
        "retained_source_add_blocked",
        "source_loss_limit",
        "paper_account_disabled",
        "paper_account_exit_only",
        "paper_max_daily_loss",
        "paper_max_weekly_loss",
        "paper_max_drawdown",
        "paper_hard_stop_drawdown",
        "paper_liquidation_pending",
    }
)

# A copy rule decided against the trade: the stops above, exposure caps, orders
# below the minimum, positions the source held before it was followed, and
# markets another copied position holds.
BLOCKED_SKIP_REASONS = FOLLOWING_STOPPED_SKIP_REASONS | frozenset(
    {
        "source_collateral_unsupported",
        "source_account_mode_unsupported",
        "preexisting_source_position",
        "source_position_already_closed",
        "opposite_paper_position",
        "manual_close_pending",
        "flip_close_pending",
        "paper_market_held_on_opposite_side",
        "paper_shared_market_requires_cross",
        "paper_market_reserved_by_other_source",
        "source_hold_below_minimum",
        "source_exposure_cap_reached",
        "total_exposure_cap_reached",
        "net_exposure_cap_reached",
        "coin_exposure_cap_reached",
        "below_min_order_notional",
        "close_below_min_order_notional",
    }
)

# The source fill asked for nothing: it closed a position paper never held, was
# folded into a later close, or the copy already had its target size.
NOTHING_TO_COPY_SKIP_REASONS = frozenset(
    {
        "no_matching_paper_position",
        "close_already_pending",
        "invalid_close_size",
        "close_aggregated",
        "target_position_reached",
        "waiting_for_minimum",
        "unsupported_source_fill_direction",
    }
)


def planned_copy_action(part_action: str) -> str | None:
    """The plan a fill row keeps; parts made without a plan keep none."""

    return part_action if part_action in PLANNED_ACTIONS else None


def copy_intent(*, action: str, planned_action: str | None) -> CopyIntent:
    """Entry or exit by what paper did, or for a skip by what it planned."""

    if action in ENTRY_FILL_ACTIONS or planned_action in ENTRY_PLANNED_ACTIONS:
        return "entry"
    if action in EXIT_FILL_ACTIONS or planned_action in EXIT_PLANNED_ACTIONS:
        return "exit"
    return "unknown"


def skip_outcome(reason: str | None) -> SkipOutcome:
    """A reason this version does not know counts as missed, so the missed share
    never looks better than it is."""

    if reason in BLOCKED_SKIP_REASONS:
        return "blocked"
    if reason in NOTHING_TO_COPY_SKIP_REASONS:
        return "nothing_to_copy"
    return "missed"


def is_known_skip_reason(reason: str | None) -> bool:
    return (
        reason in MISSED_SKIP_REASONS
        or reason in BLOCKED_SKIP_REASONS
        or reason in NOTHING_TO_COPY_SKIP_REASONS
    )
