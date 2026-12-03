"""Target-position entry sizing shared by paper and live copy trading."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.config import Settings
from app.services.trading_core import (
    EntryExposure,
    EntrySizingLimits,
    copy_allocation_pct,
    entry_exposure_room,
    plan_entry_sizing,
    source_position_after_fill,
)

LIMITS = EntrySizingLimits(
    min_order_notional_usd=Decimal("10"),
    min_order_round_up_ratio=Decimal("0.5"),
    max_source_exposure_multiple=Decimal("3"),
    max_total_exposure_multiple=Decimal("3"),
    max_net_exposure_multiple=Decimal("1.5"),
    max_coin_exposure_multiple=Decimal("0.5"),
)


def exposure_of(
    *,
    source: Decimal | str = "0",
    account: Decimal | str = "0",
    side_net: Decimal | str = "0",
    coin: Decimal | str = "0",
) -> EntryExposure:
    return EntryExposure(
        source_usd=Decimal(source),
        account_usd=Decimal(account),
        side_net_usd=Decimal(side_net),
        coin_usd=Decimal(coin),
    )


def size(
    *,
    opening: bool = False,
    allocation_usd: str = "200",
    account_equity_usd: str = "1000",
    source_equity_usd: str = "1000000",
    source_fill_size: str = "1",
    source_position_after: str = "1",
    current_position_size: str = "0",
    price: str = "100",
    source_exposure_usd: str = "0",
    account_exposure_usd: str = "0",
    side_net_exposure_usd: str = "0",
    coin_exposure_usd: str = "0",
    limits: EntrySizingLimits = LIMITS,
    fill_only: bool = False,
):
    return plan_entry_sizing(
        opening=opening,
        fill_only=fill_only,
        allocation_usd=Decimal(allocation_usd),
        account_equity_usd=Decimal(account_equity_usd),
        source_equity_usd=Decimal(source_equity_usd),
        source_fill_size=Decimal(source_fill_size),
        source_position_after=Decimal(source_position_after),
        current_position_size=Decimal(current_position_size),
        price=Decimal(price),
        exposure=exposure_of(
            source=source_exposure_usd,
            account=account_exposure_usd,
            side_net=side_net_exposure_usd,
            coin=coin_exposure_usd,
        ),
        limits=limits,
    )


# Copy ratio in these examples: 200 / 1,000,000 = 0.0002. At price 100 one
# source coin therefore maps to $0.02 of target notional.


def test_opening_below_the_minimum_is_rounded_up_to_one_minimum_order() -> None:
    decision = size(opening=True, source_fill_size="10", source_position_after="10")

    assert decision.skip_reason is None
    assert decision.notional_usd == Decimal("10")
    assert decision.rounded_up
    assert decision.desired_notional_usd == Decimal("0.2")


def test_opening_above_the_minimum_copies_the_proportional_size() -> None:
    decision = size(opening=True, source_fill_size="2500", source_position_after="2500")

    assert decision.notional_usd == Decimal("50")
    assert not decision.rounded_up


def test_opening_is_trimmed_to_the_remaining_exposure_room() -> None:
    decision = size(
        opening=True,
        source_fill_size="5000",
        source_position_after="5000",
        source_exposure_usd="550",
    )

    assert decision.notional_usd == Decimal("50")
    assert decision.capped


def test_opening_is_skipped_when_the_room_cannot_fit_a_minimum_order() -> None:
    decision = size(opening=True, source_exposure_usd="595")

    assert decision.skip_reason == "source_exposure_cap_reached"
    assert decision.notional_usd == Decimal("0")


def test_add_copies_the_gap_to_the_target_position() -> None:
    decision = size(
        source_fill_size="1000",
        source_position_after="2000",
        current_position_size="0.1",
    )

    assert decision.target_notional_usd == Decimal("40")
    assert decision.notional_usd == Decimal("30")


def test_add_rounds_up_when_the_gap_is_at_least_half_a_minimum_order() -> None:
    decision = size(
        source_fill_size="500",
        source_position_after="750",
        current_position_size="0.1",
    )

    assert decision.notional_usd == Decimal("10")
    assert decision.rounded_up
    assert decision.desired_notional_usd == Decimal("5")


def test_add_is_skipped_when_the_gap_is_below_half_a_minimum_order() -> None:
    decision = size(
        source_fill_size="200",
        source_position_after="700",
        current_position_size="0.1",
    )

    assert decision.skip_reason == "below_min_order_notional"


def test_add_is_skipped_once_the_target_position_is_reached() -> None:
    decision = size(source_fill_size="10", source_position_after="400", current_position_size="0.1")

    assert decision.skip_reason == "target_position_reached"


def test_add_never_chases_more_than_its_own_fill_plus_one_minimum_order() -> None:
    decision = size(
        source_fill_size="1000",
        source_position_after="100000",
        current_position_size="0",
    )

    assert decision.target_notional_usd == Decimal("2000")
    assert decision.notional_usd == Decimal("30")


def test_fill_only_copies_the_fill_and_never_the_part_the_source_held_before() -> None:
    # The source held 97,500 coins before this 2,500 coin add: the target is
    # $2,000, the fill's own share $50.
    decision = size(
        opening=True,
        fill_only=True,
        source_fill_size="2500",
        source_position_after="100000",
    )

    assert decision.target_notional_usd == Decimal("2000")
    assert decision.notional_usd == Decimal("50")
    assert not decision.rounded_up
    assert not decision.capped


@pytest.mark.parametrize("opening", [True, False])
def test_fill_only_rounds_like_an_add_whether_or_not_it_opens(opening: bool) -> None:
    def fill_of(coins: str):
        return size(
            opening=opening,
            fill_only=True,
            source_fill_size=coins,
            source_position_after="100000",
        )

    # $6 is at least half the $10 minimum, so it rounds up; $4 is skipped.
    rounded = fill_of("300")
    assert rounded.notional_usd == Decimal("10")
    assert rounded.rounded_up
    assert fill_of("200").skip_reason == "below_min_order_notional"


def test_fill_only_follows_the_fill_past_the_target_position() -> None:
    decision = size(
        fill_only=True,
        source_fill_size="1000",
        source_position_after="1000",
        current_position_size="5",
    )

    # A target add would stop at the $20 target already held; the fill adds $20.
    assert decision.target_notional_usd == Decimal("20")
    assert decision.notional_usd == Decimal("20")


def test_fill_only_stays_within_the_exposure_room() -> None:
    def with_source_exposure(used: str):
        return size(
            opening=True,
            fill_only=True,
            source_fill_size="2500",
            source_position_after="100000",
            source_exposure_usd=used,
        )

    trimmed = with_source_exposure("590")
    assert trimmed.notional_usd == Decimal("10")
    assert trimmed.capped
    assert with_source_exposure("595").skip_reason == "source_exposure_cap_reached"


def test_total_exposure_cap_reason_when_the_account_is_the_binding_limit() -> None:
    decision = size(
        source_fill_size="5000",
        source_position_after="5000",
        current_position_size="0.1",
        account_exposure_usd="2998",
    )

    assert decision.skip_reason == "total_exposure_cap_reached"


# Equity is 1000 in these examples: the net cap is 1500 and the coin cap 500.


def test_an_opening_is_trimmed_to_the_net_room_in_its_direction() -> None:
    decision = size(
        opening=True,
        source_fill_size="5000",
        source_position_after="5000",
        side_net_exposure_usd="1450",
    )

    assert decision.notional_usd == Decimal("50")
    assert decision.capped


def test_an_entry_is_skipped_when_the_account_leans_too_far_its_way() -> None:
    decision = size(opening=True, side_net_exposure_usd="1495")

    assert decision.skip_reason == "net_exposure_cap_reached"


def test_an_entry_against_the_account_lean_is_not_held_back_by_it() -> None:
    # The account is net short 1450 and the entry is long: it reduces the lean.
    decision = size(
        opening=True,
        source_fill_size="5000",
        source_position_after="5000",
        account_exposure_usd="1450",
        side_net_exposure_usd="-1450",
    )

    assert decision.skip_reason is None
    assert decision.notional_usd == Decimal("100")
    assert not decision.capped


def test_an_entry_is_skipped_when_its_coin_holds_its_share_of_equity() -> None:
    decision = size(opening=True, coin_exposure_usd="495")

    assert decision.skip_reason == "coin_exposure_cap_reached"


def test_an_add_is_trimmed_to_the_room_left_in_its_coin() -> None:
    decision = size(
        source_fill_size="1000",
        source_position_after="2000",
        current_position_size="0.1",
        coin_exposure_usd="480",
    )

    assert decision.notional_usd == Decimal("20")
    assert decision.capped


def test_the_binding_cap_is_the_smallest_room_and_the_first_listed_on_a_tie() -> None:
    equity = Decimal("1000")
    tied = exposure_of(source="300", account="2700", side_net="1200", coin="200")

    room, reason = entry_exposure_room(
        limits=LIMITS,
        allocation_usd=Decimal("200"),
        account_equity_usd=equity,
        exposure=tied,
    )

    assert room == Decimal("300")
    assert reason == "source_exposure_cap_reached"
    assert entry_exposure_room(
        limits=LIMITS,
        allocation_usd=Decimal("200"),
        account_equity_usd=equity,
        exposure=exposure_of(coin="450"),
    ) == (Decimal("50"), "coin_exposure_cap_reached")


@pytest.mark.parametrize(
    "overrides",
    [{"allocation_usd": "0"}, {"source_equity_usd": "0"}, {"price": "0"}],
)
def test_sizing_requires_positive_inputs(overrides: dict[str, str]) -> None:
    assert size(opening=True, **overrides).skip_reason == "sizing_inputs_unavailable"


@pytest.mark.parametrize(
    ("start_position", "fill_size", "expected"),
    [
        (None, "2", "2"),
        ("0", "2", "2"),
        ("3", "2", "5"),
        ("-3", "2", "5"),
    ],
)
def test_source_position_after_fill_uses_the_absolute_start_position(
    start_position: str | None,
    fill_size: str,
    expected: str,
) -> None:
    assert source_position_after_fill(
        start_position=Decimal(start_position) if start_position is not None else None,
        fill_size=Decimal(fill_size),
    ) == Decimal(expected)


def test_copy_allocation_is_an_equal_share_of_the_budget() -> None:
    settings = Settings(
        _env_file=None,
        trading_copy_top_wallet_count=5,
        trading_copy_max_total_allocation_pct=Decimal("1"),
    )

    assert copy_allocation_pct(settings) == Decimal("0.2")


def test_whale_burst_stays_within_one_minimum_order_of_the_target() -> None:
    """Replay the incident: a large wallet scales in with many tiny fills while price drops."""

    allocation = Decimal("200")
    source_equity = Decimal("2000000")
    fills = 200
    fill_coins = Decimal("50")
    position = Decimal("0")
    our_coins = Decimal("0")
    our_cost = Decimal("0")
    source_cost = Decimal("0")
    orders = 0
    for index in range(fills):
        price = Decimal("100") - Decimal("20") * Decimal(index) / Decimal(fills - 1)
        decision = plan_entry_sizing(
            opening=our_coins == 0,
            allocation_usd=allocation,
            account_equity_usd=Decimal("1000"),
            source_equity_usd=source_equity,
            source_fill_size=fill_coins,
            source_position_after=position + fill_coins,
            current_position_size=our_coins,
            price=price,
            exposure=exposure_of(
                source=our_coins * price,
                account=our_coins * price,
                side_net=our_coins * price,
                coin=our_coins * price,
            ),
            limits=LIMITS,
        )
        position += fill_coins
        source_cost += fill_coins * price
        if decision.skip_reason is None:
            orders += 1
            our_coins += decision.notional_usd / price
            our_cost += decision.notional_usd
        target = allocation / source_equity * position * price
        assert our_coins * price <= target + LIMITS.min_order_notional_usd

    final_price = Decimal("80")
    final_target = allocation / source_equity * position * final_price
    assert abs(our_coins * final_price - final_target) <= LIMITS.min_order_notional_usd
    # The previous fill-by-fill rounding placed one $10 order per fill.
    assert orders < 20
    our_average = our_cost / our_coins
    source_average = source_cost / position
    assert abs(our_average - source_average) / source_average < Decimal("0.03")


positive = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("1000000"), places=4)
coins = st.decimals(min_value=Decimal("0"), max_value=Decimal("100000"), places=4)
exposure = st.decimals(min_value=Decimal("0"), max_value=Decimal("10000"), places=2)
signed_exposure = st.decimals(min_value=Decimal("-10000"), max_value=Decimal("10000"), places=2)


@given(
    opening=st.booleans(),
    allocation=st.decimals(min_value=Decimal("1"), max_value=Decimal("5000"), places=2),
    equity=st.decimals(min_value=Decimal("1"), max_value=Decimal("10000"), places=2),
    source_equity=positive,
    fill_size=coins,
    extra_position=coins,
    current=st.decimals(min_value=Decimal("0"), max_value=Decimal("100"), places=4),
    price=positive,
    source_exposure=exposure,
    account_exposure=exposure,
    side_net_exposure=signed_exposure,
    coin_exposure=exposure,
)
def test_sizing_invariants(
    opening: bool,
    allocation: Decimal,
    equity: Decimal,
    source_equity: Decimal,
    fill_size: Decimal,
    extra_position: Decimal,
    current: Decimal,
    price: Decimal,
    source_exposure: Decimal,
    account_exposure: Decimal,
    side_net_exposure: Decimal,
    coin_exposure: Decimal,
) -> None:
    decision = plan_entry_sizing(
        opening=opening,
        allocation_usd=allocation,
        account_equity_usd=equity,
        source_equity_usd=source_equity,
        source_fill_size=fill_size,
        source_position_after=fill_size + extra_position,
        current_position_size=current,
        price=price,
        exposure=exposure_of(
            source=source_exposure,
            account=account_exposure,
            side_net=side_net_exposure,
            coin=coin_exposure,
        ),
        limits=LIMITS,
    )
    room = min(
        LIMITS.max_source_exposure_multiple * allocation - source_exposure,
        LIMITS.max_total_exposure_multiple * equity - account_exposure,
        LIMITS.max_net_exposure_multiple * equity - side_net_exposure,
        LIMITS.max_coin_exposure_multiple * equity - coin_exposure,
    )
    epsilon = Decimal("0.000001")

    assert (decision.skip_reason is None) == (decision.notional_usd > 0)
    if decision.skip_reason is not None:
        return
    assert decision.notional_usd >= LIMITS.min_order_notional_usd
    assert decision.notional_usd <= room + epsilon
    if opening:
        assert (
            decision.notional_usd
            <= max(
                decision.target_notional_usd - current * price,
                LIMITS.min_order_notional_usd,
            )
            + epsilon
        )
    else:
        assert decision.notional_usd <= (
            decision.fill_target_notional_usd + LIMITS.min_order_notional_usd + epsilon
        )
        overshoot = (1 - LIMITS.min_order_round_up_ratio) * LIMITS.min_order_notional_usd
        assert current * price + decision.notional_usd <= (
            decision.target_notional_usd + overshoot + epsilon
        )


@given(
    opening=st.booleans(),
    allocation=st.decimals(min_value=Decimal("1"), max_value=Decimal("5000"), places=2),
    equity=st.decimals(min_value=Decimal("1"), max_value=Decimal("10000"), places=2),
    source_equity=positive,
    fill_size=coins,
    extra_position=coins,
    current=st.decimals(min_value=Decimal("0"), max_value=Decimal("100"), places=4),
    price=positive,
    source_exposure=exposure,
    account_exposure=exposure,
    side_net_exposure=signed_exposure,
    coin_exposure=exposure,
)
def test_fill_only_sizing_invariants(
    opening: bool,
    allocation: Decimal,
    equity: Decimal,
    source_equity: Decimal,
    fill_size: Decimal,
    extra_position: Decimal,
    current: Decimal,
    price: Decimal,
    source_exposure: Decimal,
    account_exposure: Decimal,
    side_net_exposure: Decimal,
    coin_exposure: Decimal,
) -> None:
    decision = plan_entry_sizing(
        opening=opening,
        fill_only=True,
        allocation_usd=allocation,
        account_equity_usd=equity,
        source_equity_usd=source_equity,
        source_fill_size=fill_size,
        source_position_after=fill_size + extra_position,
        current_position_size=current,
        price=price,
        exposure=exposure_of(
            source=source_exposure,
            account=account_exposure,
            side_net=side_net_exposure,
            coin=coin_exposure,
        ),
        limits=LIMITS,
    )
    room = min(
        LIMITS.max_source_exposure_multiple * allocation - source_exposure,
        LIMITS.max_total_exposure_multiple * equity - account_exposure,
        LIMITS.max_net_exposure_multiple * equity - side_net_exposure,
        LIMITS.max_coin_exposure_multiple * equity - coin_exposure,
    )
    epsilon = Decimal("0.000001")
    minimum = LIMITS.min_order_notional_usd

    assert (decision.skip_reason is None) == (decision.notional_usd > 0)
    if decision.skip_reason is not None:
        return
    assert decision.notional_usd >= minimum
    assert decision.notional_usd <= room + epsilon
    # The fill's own share alone, rounded up to the minimum at most from half of it.
    assert decision.notional_usd <= max(decision.fill_target_notional_usd, minimum) + epsilon
    assert decision.fill_target_notional_usd >= LIMITS.min_order_round_up_ratio * minimum
