"""The shared entry and exit rules both copy engines apply."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services import copy_decision
from app.services.copy_decision import (
    CopyPosition,
    aggregate_below_min_close,
    decide_close,
    decide_entry,
    entry_precheck,
)
from app.services.copy_risk_rules import (
    AccountLossState,
    account_loss_breach,
    account_loss_breaches,
    loss_limit_windows,
    restart_breached_loss_limits,
    source_loss_limit_usd,
)
from app.services.copy_signal_service import (
    ExecutionMarketPrices,
    SourceAccountState,
    SourceCurrentPosition,
    SourceFillPart,
)
from app.services.copy_types import CopySourceAllocation
from app.services.live_copy_service import LIVE_DECISION_REASONS
from app.services.paper_experiments import PaperExperimentRules
from app.services.paper_trading_service import PAPER_DECISION_REASONS
from app.services.trading_core import EntryExposure

SETTINGS = Settings(
    _env_file=None,
    trading_copy_max_price_drift_bps=Decimal("30"),
    trading_copy_max_entry_age_seconds=0,
)
PRICES = ExecutionMarketPrices(prices={"BTC": Decimal("100")}, sources={"BTC": "test"})


def fill(price: str = "100") -> dict:
    return {
        "externalFillId": "fill-1",
        "coin": "BTC",
        "price": price,
        "timestampMs": int(datetime.now(UTC).timestamp() * 1000),
    }


def entry_part(*, start_position: str | None = "0", size: str = "10") -> SourceFillPart:
    return SourceFillPart(
        action="open",
        side="long",
        source_size=Decimal(size),
        source_notional_usd=Decimal(size) * Decimal("100"),
        sequence_index=0,
        start_position=Decimal(start_position) if start_position is not None else None,
    )


def close_part(close_ratio: str | None) -> SourceFillPart:
    return SourceFillPart(
        action="close",
        side="long",
        source_size=Decimal("1"),
        source_notional_usd=Decimal("100"),
        sequence_index=0,
        close_ratio=Decimal(close_ratio) if close_ratio is not None else None,
    )


def source_state(*, holds: bool) -> SourceAccountState:
    return SourceAccountState(
        dex="",
        perp_equity=Decimal("10000"),
        account_mode="default",
        collateral_token=0,
        size_decimals={"BTC": 5},
        leverage_by_coin={"BTC": Decimal("5")},
        positions_by_coin=(
            {"BTC": SourceCurrentPosition(coin="BTC", side="long", size=Decimal("5"))}
            if holds
            else {}
        ),
    )


def entry(**overrides: object):
    options: dict = {
        "fill": fill(),
        "part": entry_part(),
        "position": None,
        "allocation": CopySourceAllocation(
            source_wallet="0xsource",
            source_label=None,
            rank=1,
            pool_rank=1,
            score=Decimal("90"),
            allocation_pct=Decimal("0.2"),
            active=overrides.pop("allocation_active", True),
            has_realtime_slot=True,
            status_reason="active",
            typical_hold_hours=overrides.pop("typical_hold_hours", None),
        ),
        "account_equity_usd": Decimal("1000"),
        "source_equity_usd": Decimal("10000"),
        "source_state": source_state(holds=True),
        "source_leverage": Decimal("5"),
        "market_prices": PRICES,
        "exposure": EntryExposure(
            source_usd=Decimal("0"),
            account_usd=Decimal("0"),
            side_net_usd=Decimal("0"),
            coin_usd=Decimal("0"),
        ),
        "settings": SETTINGS,
        "min_order_notional_usd": Decimal("10"),
        "slippage_bps": Decimal("0"),
        "latency_ms": 0,
    }
    options.update(overrides)
    return decide_entry(**options)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"source_state": None}, "source_account_state_missing"),
        ({"fill": fill(price="0")}, copy_decision.INVALID_SOURCE_PRICE),
        ({"part": entry_part(start_position="3")}, copy_decision.PREEXISTING_SOURCE_POSITION),
        (
            {"position": CopyPosition(side="short", size=Decimal("1"))},
            copy_decision.OPPOSITE_POSITION,
        ),
        ({"allocation_active": False}, copy_decision.ALLOCATION_INACTIVE),
        (
            {
                "allocation_active": False,
                "position": CopyPosition(side="long", size=Decimal("1")),
                "part": entry_part(start_position="100"),
            },
            copy_decision.ALLOCATION_INACTIVE_ADD,
        ),
        ({"source_equity_usd": Decimal("0")}, copy_decision.SOURCE_EQUITY_MISSING),
        (
            {"market_prices": ExecutionMarketPrices(prices={}, sources={})},
            copy_decision.EXECUTION_PRICE_UNAVAILABLE,
        ),
        (
            {"market_prices": ExecutionMarketPrices(prices={"BTC": Decimal("101")}, sources={})},
            copy_decision.PRICE_DRIFT_TOO_HIGH,
        ),
        (
            {
                "position": CopyPosition(side="long", size=Decimal("1")),
                "part": entry_part(start_position=None),
            },
            copy_decision.SOURCE_POSITION_UNKNOWN,
        ),
    ],
)
def test_entry_rules_report_the_first_failing_reason(overrides: dict, reason: str) -> None:
    assert entry(**overrides).reason == reason


def test_only_an_experiment_asks_how_long_the_source_holds() -> None:
    rules = PaperExperimentRules(min_source_hold_hours=Decimal("1"))
    held = CopyPosition(side="long", size=Decimal("1"))
    add = entry_part(start_position="100")

    for hold in (None, Decimal("0.5")):
        assert entry(typical_hold_hours=hold).approved
        blocked = entry(experiment=rules, typical_hold_hours=hold)
        assert blocked.reason == copy_decision.SOURCE_HOLD_BELOW_MINIMUM
        grown = entry(experiment=rules, typical_hold_hours=hold, position=held, part=add)
        assert grown.reason == copy_decision.SOURCE_HOLD_BELOW_MINIMUM
    assert entry(experiment=rules, typical_hold_hours=Decimal("1")).approved
    # A source that stopped being copied keeps its own, more important reason.
    assert (
        entry(experiment=rules, allocation_active=False).reason == copy_decision.ALLOCATION_INACTIVE
    )


def test_an_approved_entry_carries_the_sized_order() -> None:
    decision = entry(part=entry_part(size="100"))

    # Target: 200 USD allocation / 10,000 source equity * 100 coins * 100 USD.
    assert decision.approved
    assert decision.action == "open"
    assert decision.notional_usd == Decimal("200")
    assert decision.size == Decimal("2")
    assert decision.margin_usd == Decimal("40")


def test_an_add_is_named_add_and_sized_against_the_target() -> None:
    decision = entry(
        position=CopyPosition(side="long", size=Decimal("1")),
        part=entry_part(start_position="100", size="100"),
    )

    assert decision.approved
    assert decision.action == "add"


def test_the_join_experiment_opens_a_preexisting_position_with_the_add_alone() -> None:
    # The source held 300 coins before this 100 coin add.
    part = entry_part(start_position="300", size="100")

    decision = entry(part=part, join_preexisting=True)

    # Only the add's share: 200 USD / 10,000 * 100 coins * 100 USD, not the
    # 800 USD target of all 400 coins.
    assert decision.approved
    assert decision.joined
    assert decision.action == "open"
    assert decision.sizing is not None
    assert decision.sizing.target_notional_usd == Decimal("800")
    assert decision.notional_usd == Decimal("200")
    # The live rules skip the same add.
    assert entry(part=part).reason == copy_decision.PREEXISTING_SOURCE_POSITION


def test_the_join_experiment_leaves_an_opening_of_a_new_position_as_it_is() -> None:
    decision = entry(part=entry_part(size="100"), join_preexisting=True)

    assert decision.approved
    assert not decision.joined
    assert decision.notional_usd == entry(part=entry_part(size="100")).notional_usd


def test_the_join_experiment_never_opens_a_copy_of_a_reduce_only_source() -> None:
    assert (
        entry_precheck(
            part=entry_part(start_position="300"),
            position=None,
            allocation_active=False,
            source_price=Decimal("100"),
            join_preexisting=True,
        )
        == copy_decision.ALLOCATION_INACTIVE
    )


def test_a_joined_copy_follows_later_adds_with_their_own_share_only() -> None:
    position = CopyPosition(side="long", size=Decimal("2"))
    part = entry_part(start_position="400", size="100")

    joined = entry(position=position, part=part, follow_fill_only=True)
    tracked = entry(position=position, part=part)

    # The add's own 200 USD share; a target add would also chase 10 USD of the
    # 800 USD gap to the 1,000 USD target.
    assert joined.approved
    assert joined.action == "add"
    assert not joined.joined
    assert joined.notional_usd == Decimal("200")
    assert tracked.notional_usd == Decimal("210")


def test_precheck_needs_no_prices() -> None:
    assert (
        entry_precheck(
            part=entry_part(),
            position=None,
            allocation_active=True,
            source_price=Decimal("100"),
        )
        is None
    )


def test_entries_are_judged_by_their_age_at_the_first_observation() -> None:
    settings = Settings(_env_file=None, trading_copy_max_entry_age_seconds=20)
    filled_at = datetime(2026, 1, 1, tzinfo=UTC)
    source_fill = {"timestampMs": int(filled_at.timestamp() * 1000)}

    def admission(first_observed_at: datetime | None) -> str | None:
        return copy_decision.entry_admission_reason(
            source_fill,
            first_observed_at=first_observed_at,
            settings=settings,
        )

    # The time of processing never matters, only when the fill was first stored.
    assert admission(filled_at + timedelta(seconds=19)) is None
    assert admission((filled_at + timedelta(seconds=19)).replace(tzinfo=None)) is None
    assert admission(filled_at + timedelta(seconds=21)) == copy_decision.SOURCE_FILL_TOO_OLD
    assert admission(None) == copy_decision.FIRST_OBSERVATION_MISSING


def test_a_reduce_only_source_still_reports_an_opposite_position_first() -> None:
    assert (
        entry_precheck(
            part=entry_part(start_position="100"),
            position=CopyPosition(side="short", size=Decimal("1")),
            allocation_active=False,
            source_price=Decimal("100"),
        )
        == copy_decision.OPPOSITE_POSITION
    )


def close(**overrides: object):
    options: dict = {
        "fill": fill(),
        "part": close_part("0.5"),
        "position": CopyPosition(side="long", size=Decimal("1")),
        "available_size": Decimal("1"),
        "source_account_state": source_state(holds=True),
        "market_prices": PRICES,
        "settings": SETTINGS,
        "min_order_notional_usd": Decimal("10"),
        "slippage_bps": Decimal("0"),
        "latency_ms": 0,
    }
    options.update(overrides)
    return decide_close(**options)


def test_exits_follow_the_source_close_ratio() -> None:
    decision = close()

    assert decision.approved
    assert decision.close_size == Decimal("0.5")
    assert not decision.final_close


def test_a_final_source_close_closes_everything_without_a_ratio() -> None:
    decision = close(part=close_part(None), source_account_state=source_state(holds=False))

    assert decision.approved
    assert decision.final_close
    assert decision.close_size == Decimal("1")


def test_exits_are_never_blocked_by_price_drift() -> None:
    crashed = ExecutionMarketPrices(prices={"BTC": Decimal("50")}, sources={})

    assert close(market_prices=crashed).approved


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"position": None}, copy_decision.MATCHING_POSITION_MISSING),
        ({"available_size": Decimal("0")}, copy_decision.CLOSE_ALREADY_PENDING),
        ({"part": close_part(None)}, copy_decision.CLOSE_RATIO_MISSING),
    ],
)
def test_exit_rules_report_why_nothing_closes(overrides: dict, reason: str) -> None:
    assert close(**overrides).reason == reason


def test_small_partial_closes_are_combined_before_they_are_sent() -> None:
    small = close(part=close_part("0.05"))
    assert small.needs_aggregation
    assert not small.approved

    still_small = aggregate_below_min_close(
        small,
        previous_skipped_size=Decimal("0.02"),
        available_size=Decimal("1"),
        min_order_notional_usd=Decimal("10"),
    )
    combined = aggregate_below_min_close(
        small,
        previous_skipped_size=Decimal("0.06"),
        available_size=Decimal("1"),
        min_order_notional_usd=Decimal("10"),
    )

    assert still_small.reason == copy_decision.CLOSE_BELOW_MIN_ORDER
    assert combined.approved
    assert combined.aggregated
    assert combined.close_size == Decimal("0.11")


def test_both_engines_name_every_shared_reason() -> None:
    shared_entry = {
        copy_decision.FIRST_OBSERVATION_MISSING,
        copy_decision.SOURCE_FILL_TOO_OLD,
        copy_decision.INVALID_SOURCE_PRICE,
        copy_decision.OPPOSITE_POSITION,
        copy_decision.ALLOCATION_INACTIVE,
        copy_decision.ALLOCATION_INACTIVE_ADD,
        copy_decision.MATCHING_POSITION_MISSING,
        copy_decision.CLOSE_RATIO_MISSING,
        copy_decision.CLOSE_SIZE_ZERO,
    }

    assert shared_entry <= set(PAPER_DECISION_REASONS)
    assert shared_entry <= set(LIVE_DECISION_REASONS)


def test_account_loss_breach_reports_a_latching_limit_before_the_daily_pause() -> None:
    settings = Settings(
        _env_file=None,
        live_trading_max_daily_loss_pct=Decimal("0.10"),
        live_trading_max_weekly_loss_pct=Decimal("0.20"),
        live_trading_max_drawdown_pct=Decimal("0.25"),
    )

    assert account_loss_breach(None, settings=settings) is None
    assert (
        account_loss_breach(
            AccountLossState(Decimal("0.05"), Decimal("0.05"), Decimal("0.05")),
            settings=settings,
        )
        is None
    )
    breach = account_loss_breach(
        AccountLossState(Decimal("0.05"), Decimal("0.21"), Decimal("0.30")),
        settings=settings,
    )
    assert breach is not None
    assert breach.rule == "max_weekly_loss"
    assert breach.latching
    every_limit = AccountLossState(Decimal("0.30"), Decimal("0.30"), Decimal("0.30"))
    assert [item.rule for item in account_loss_breaches(every_limit, settings=settings)] == [
        "max_weekly_loss",
        "max_drawdown",
        "max_daily_loss",
    ]
    daily = account_loss_breach(
        AccountLossState(Decimal("0.12"), Decimal("0.12"), Decimal("0.12")),
        settings=settings,
    )
    assert daily is not None
    assert daily.rule == "max_daily_loss"
    # The rolling 24 hour limit pauses entries and lifts by itself.
    assert not daily.latching


def test_a_restart_only_restarts_the_breached_limits() -> None:
    settings = Settings(
        _env_file=None,
        live_trading_max_daily_loss_pct=Decimal("0.10"),
        live_trading_max_weekly_loss_pct=Decimal("0.20"),
        live_trading_max_drawdown_pct=Decimal("0.25"),
    )
    now = datetime(2026, 12, 5, tzinfo=UTC)
    account = SimpleNamespace(
        daily_loss_reset_at=None,
        weekly_loss_reset_at=None,
        drawdown_reset_at=None,
    )

    restarted = restart_breached_loss_limits(
        account,
        AccountLossState(Decimal("0.12"), Decimal("0.18"), Decimal("0.22")),
        settings=settings,
        now=now,
    )

    assert [entry["rule"] for entry in restarted] == ["max_daily_loss"]
    assert account.daily_loss_reset_at == now
    # The 7 day window and the drawdown peak keep counting the reviewed loss.
    assert account.weekly_loss_reset_at is None
    assert account.drawdown_reset_at is None
    assert loss_limit_windows(account).daily_since == now


def test_a_restart_after_the_hard_stop_restarts_the_drawdown_peak() -> None:
    settings = Settings(
        _env_file=None,
        live_trading_max_daily_loss_pct=Decimal("0"),
        live_trading_max_weekly_loss_pct=Decimal("0"),
        live_trading_max_drawdown_pct=Decimal("0"),
        live_trading_hard_stop_drawdown_pct=Decimal("0.40"),
    )
    now = datetime(2026, 12, 5, tzinfo=UTC)
    account = SimpleNamespace(
        daily_loss_reset_at=None,
        weekly_loss_reset_at=None,
        drawdown_reset_at=None,
    )

    restarted = restart_breached_loss_limits(
        account,
        AccountLossState(Decimal("0"), Decimal("0"), Decimal("0.45")),
        settings=settings,
        now=now,
    )

    assert [entry["rule"] for entry in restarted] == ["max_drawdown"]
    assert account.drawdown_reset_at == now


def test_source_loss_limit_scales_with_equity_and_can_be_disabled() -> None:
    enabled = Settings(_env_file=None, live_trading_max_source_loss_pct=Decimal("0.05"))
    disabled = Settings(_env_file=None, live_trading_max_source_loss_pct=Decimal("0"))

    assert source_loss_limit_usd(equity_usd=Decimal("1000"), settings=enabled) == Decimal("50")
    assert source_loss_limit_usd(equity_usd=Decimal("1000"), settings=disabled) is None


def test_an_entry_follows_activation_only_when_traded_and_stored_after_it() -> None:
    activated_at = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    activation_ms = int(activated_at.timestamp() * 1000)

    def follows(*, traded_ms: int, stored_at: datetime | None) -> bool:
        return copy_decision.entry_follows_activation(
            source_timestamp_ms=traded_ms,
            first_observed_at=stored_at,
            activated_at=activated_at,
        )

    after = activated_at + timedelta(seconds=2)
    assert follows(traded_ms=activation_ms, stored_at=activated_at)
    assert follows(traded_ms=activation_ms + 1000, stored_at=after)
    # Traded before the account followed the source, whenever it was stored.
    assert not follows(traded_ms=activation_ms - 1, stored_at=after)
    # Stored before the activation: the account never saw it arrive.
    assert not follows(
        traded_ms=activation_ms + 1000, stored_at=activated_at - timedelta(seconds=1)
    )
    assert not follows(traded_ms=activation_ms + 1000, stored_at=None)
    # A stored time without a zone is UTC.
    assert follows(traded_ms=activation_ms, stored_at=after.replace(tzinfo=None))
