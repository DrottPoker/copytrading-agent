"""Cross-engine invariants for the order that can actually be submitted."""

from dataclasses import replace
from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.db.models import TradingOrder
from app.integrations.hyperliquid_live_client import (
    HyperliquidLiveTradingConfigurationError,
    live_order_wire_values,
)
from app.services.copy_signal_service import SourceAccountState, plan_source_fill
from app.services.live_order_submission import live_copy_capacity_order_reservation
from app.services.market_fees import MarketFeeTerms
from app.services.order_precision import normalize_perp_entry
from app.services.trading_core import (
    EntryExposure,
    entry_exposure_room,
    entry_sizing_limits,
    source_position_after_fill,
)

from .test_copy_decision import SETTINGS, entry, entry_part
from .test_hyperliquid_live_client import FakeExchange, FakeInfo, live_test_intent


def verified(digits):
    return SourceAccountState(
        dex="",
        perp_equity=D(10000),
        account_mode="default",
        collateral_token=0,
        size_decimals={"BTC": digits},
        positions_by_coin={},
        leverage_by_coin={"BTC": D(5)},
    )


@given(
    digits=st.integers(0, 6),
    reserved=st.integers(0, 500),
    filled=st.integers(0, 500),
    directional=st.integers(-1000, 2000),
    target=st.integers(1, 3000),
)
def test_lot_bumps_and_unfilled_orders_obey_all_caps(digits, reserved, filled, directional, target):
    order = TradingOrder(
        status="submitted",
        requested_size=D(reserved) / 100,
        requested_notional_usd=D(reserved),
        filled_size=D(min(filled, reserved)) / 100,
    )
    outstanding = live_copy_capacity_order_reservation(
        order, materialized_size=D(min(filled, reserved)) / 100
    )
    assert abs(outstanding - D(max(reserved - filled, 0))) < D("0.00000001")
    gross = D(max(abs(directional), filled)) + outstanding
    exposure = EntryExposure(
        source_usd=outstanding,
        account_usd=gross,
        side_net_usd=D(directional) + outstanding,
        coin_usd=D(filled) + outstanding,
    )
    decision = entry(
        part=entry_part(size=str(D(target) / 100)), source_state=verified(digits), exposure=exposure
    )
    room, _ = entry_exposure_room(
        limits=entry_sizing_limits(SETTINGS),
        allocation_usd=D(200),
        account_equity_usd=D(1000),
        exposure=exposure,
    )
    if decision.approved:
        assert decision.notional_usd <= room
        assert decision.notional_usd == decision.size * decision.execution_context.execution_price
        assert decision.notional_usd >= D(10) + SETTINGS.live_trading_min_order_notional_buffer_usd
        assert decision.size == decision.size.quantize(D(1).scaleb(-digits))
    else:
        assert decision.notional_usd == 0


def test_minimum_raised_to_one_lot_cannot_cross_the_coin_cap():
    room = SETTINGS.trading_copy_max_coin_exposure_multiple * 1000
    blocked = entry(
        part=entry_part(size="0.001"),
        source_state=verified(0),
        exposure=EntryExposure(D(0), D(0), D(0), room - D(15)),
    )
    assert blocked.reason == "coin_exposure_cap_reached"
    accepted = entry(part=entry_part(size="0.001"), source_state=verified(0))
    assert accepted.size == 1 and D(accepted.sizing_audit["wireExcessUsd"]) == D("99.998")


@given(
    digits=st.integers(0, 6),
    price=st.decimals(min_value="1", max_value="150000", places=5),
    size=st.decimals(min_value="0.00000001", max_value="10", places=8),
    buy=st.booleans(),
)
def test_sdk_wire_cannot_change_normalized_values(digits, price, size, buy):
    wire = normalize_perp_entry(
        size=size, price=price, is_buy=buy, digits=digits, minimum=D(10), buffer=D("0.1")
    )
    intent = replace(
        live_test_intent(
            limit_price=wire.limit_price, size=wire.size, is_buy=buy, notional_usd=wire.notional_usd
        ),
        sizing_audit={"sizeDecimals": digits},
    )

    def submit(precision):
        exchange = FakeExchange(info=FakeInfo(assets={"BTC": 0}, size_decimals={0: precision}))
        return live_order_wire_values(
            intent,
            exchange=exchange,
            min_order_notional_usd=D(10),
            min_order_notional_buffer_usd=D("0.1"),
            adjust_to_min_order=True,
        )

    assert submit(digits) == wire
    with pytest.raises(HyperliquidLiveTradingConfigurationError):
        submit((digits + 1) % 7)


@given(token=st.integers(1, 10000))
def test_new_collateral_never_inherits_a_usdc_balance(token):
    state = replace(verified(3), collateral_token=token)
    assert entry(source_state=state).reason == "source_collateral_unsupported"
    assert (
        entry(source_state=replace(state, collateral_token=None)).reason
        == "source_market_metadata_unavailable"
    )


def test_large_integer_limit_is_already_valid():
    assert (
        normalize_perp_entry(
            size=D(1), price=D(123456), is_buy=False, digits=5, minimum=D(10), buffer=D(0)
        ).limit_price
        == 123456
    )


@pytest.mark.parametrize(("buy", "expected"), [(True, 123456), (False, 123457)])
def test_fractional_limit_above_five_digits_uses_nearest_safe_integer(buy, expected):
    assert (
        normalize_perp_entry(
            size=D(1), price=D("123456.78"), is_buy=buy, digits=5, minimum=D(10), buffer=D(0)
        ).limit_price
        == expected
    )


@given(
    long=st.booleans(),
    held=st.integers(1, 1000000),
    dust=st.integers(1, 100),
    add=st.integers(1, 1000000),
)
def test_split_flip_counts_only_new_side_quantity(long, held, dust, add):
    start = D(held) * (1 if long else -1)
    residual = D(dust) / 10**8
    close, opening = plan_source_fill(
        {
            "price": "100",
            "size": str(abs(start) + residual),
            "rawJson": {
                "startPosition": str(start),
                "dir": "Long > Short" if long else "Short > Long",
            },
        }
    )
    assert close.source_size == abs(start)
    assert opening.start_position == 0 and opening.source_size == residual
    next_start = residual * (-1 if long else 1)
    assert (
        source_position_after_fill(start_position=next_start, fill_size=D(add))
        == opening.source_size + add
    )


def test_short_lot_and_pending_reservation_count_the_higher_observed_price():
    room = SETTINGS.trading_copy_max_coin_exposure_multiple * 1000
    blocked = entry(
        part=replace(entry_part(size="0.001"), side="short"),
        source_state=verified(0),
        slippage_bps=D("20"),
        exposure=EntryExposure(D(0), D(0), D(0), room - D("99.90")),
    )
    assert blocked.reason == "coin_exposure_cap_reached"
    order = TradingOrder(
        status="submitted",
        requested_size=D(1),
        requested_notional_usd=D("99.80"),
        raw_payload={"tradeIntent": {"observedPrice": "100"}},
    )
    assert live_copy_capacity_order_reservation(order, materialized_size=D("0.3")) == D("70")


def test_market_fees_and_reference_capital_change_the_recorded_inputs():
    state = verified(4)
    base = entry(source_state=state).sizing_audit
    fee = entry(
        source_state=replace(state, fee_terms={"BTC": MarketFeeTerms(deployer_fee_scale=D(1))})
    ).sizing_audit
    capital = entry(source_state=state, account_equity_usd=D(800)).sizing_audit
    assert len({audit["inputFingerprint"] for audit in (base, fee, capital)}) == 3
    assert len({audit["policyFingerprint"] for audit in (base, fee, capital)}) == 1
    assert D(fee["estimatedFeeUsd"]) == 2 * D(base["estimatedFeeUsd"])
