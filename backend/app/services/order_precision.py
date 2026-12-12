"""Decimal lot, tick and minimum handling shared by simulation and exchange orders."""

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal

PRICE_SIGNIFICANT_DIGITS = 5
PERP_MAX_PRICE_DECIMALS = 6


@dataclass(frozen=True)
class OrderValues:
    size: Decimal
    limit_price: Decimal
    notional_usd: Decimal
    size_decimals: int
    price_decimals: int


def normalize_order(
    *,
    size: Decimal,
    limit_price: Decimal,
    is_buy: bool,
    reduce_only: bool,
    size_decimals: int,
    price_decimals: int,
    min_order_notional_usd: Decimal,
    min_order_notional_buffer_usd: Decimal,
    adjust_to_min_order: bool,
) -> OrderValues:
    limit_price = wire_price(
        limit_price,
        is_buy=is_buy,
        max_decimal_places=price_decimals,
    )
    size = wire_size(
        size,
        size_decimals=size_decimals,
        rounding=ROUND_DOWN,
    )
    notional_usd = size * limit_price
    exchange_min_order_notional = max(min_order_notional_usd, Decimal("0"))
    min_order_buffer = max(min_order_notional_buffer_usd, Decimal("0"))
    wire_min_order_notional = (
        exchange_min_order_notional
        if reduce_only
        else exchange_min_order_notional + min_order_buffer
    )

    if (
        adjust_to_min_order
        and wire_min_order_notional > Decimal("0")
        and notional_usd < wire_min_order_notional
    ):
        adjusted_size = wire_min_size(
            wire_min_order_notional, limit_price=limit_price, size_decimals=size_decimals
        )
        adjusted_notional = adjusted_size * limit_price
        if adjusted_notional >= wire_min_order_notional:
            size = adjusted_size
            notional_usd = adjusted_notional

    if size <= Decimal("0"):
        raise ValueError("Live order size is below Hyperliquid lot precision.")
    if limit_price <= Decimal("0"):
        raise ValueError("Live order limit price is below Hyperliquid tick precision.")
    minimum_after_rounding = (
        wire_min_order_notional
        if not reduce_only and adjust_to_min_order
        else exchange_min_order_notional
    )
    if minimum_after_rounding > Decimal("0") and notional_usd < minimum_after_rounding:
        raise ValueError("Live order notional is below the configured minimum after lot rounding.")

    return OrderValues(
        size=size,
        limit_price=limit_price,
        notional_usd=notional_usd,
        size_decimals=size_decimals,
        price_decimals=price_decimals,
    )


def wire_size(
    size: Decimal,
    *,
    size_decimals: int,
    rounding: str,
) -> Decimal:
    return size.quantize(decimal_quantum(size_decimals), rounding=rounding)


def wire_min_size(
    notional_usd: Decimal,
    *,
    limit_price: Decimal,
    size_decimals: int,
) -> Decimal:
    if limit_price <= Decimal("0"):
        return Decimal("0")
    return wire_size(
        notional_usd / limit_price,
        size_decimals=size_decimals,
        rounding=ROUND_UP,
    )


def wire_price(
    price: Decimal,
    *,
    is_buy: bool,
    max_decimal_places: int,
) -> Decimal:
    rounding = ROUND_DOWN if is_buy else ROUND_UP
    if price.adjusted() >= PRICE_SIGNIFICANT_DIGITS - 1:
        return price.to_integral_value(rounding=rounding)
    significant_price = round_to_significant_digits(
        price,
        digits=PRICE_SIGNIFICANT_DIGITS,
        rounding=rounding,
    )
    return significant_price.quantize(
        decimal_quantum(max_decimal_places),
        rounding=rounding,
    )


def round_to_significant_digits(
    value: Decimal,
    *,
    digits: int,
    rounding: str,
) -> Decimal:
    if value <= Decimal("0"):
        return value
    quantize_exponent = value.adjusted() - digits + 1
    return value.quantize(Decimal("1").scaleb(quantize_exponent), rounding=rounding)


def decimal_quantum(decimal_places: int) -> Decimal:
    return Decimal("1").scaleb(-max(decimal_places, 0))


def normalize_perp_entry(
    *, size: Decimal, price: Decimal, is_buy: bool, digits: int, minimum: Decimal, buffer: Decimal
) -> OrderValues:
    if not 0 <= digits <= PERP_MAX_PRICE_DECIMALS or size <= 0 or price <= 0:
        raise ValueError("Invalid perp market precision or entry")
    return normalize_order(
        size=size,
        limit_price=price,
        is_buy=is_buy,
        reduce_only=False,
        size_decimals=digits,
        price_decimals=PERP_MAX_PRICE_DECIMALS - digits,
        min_order_notional_usd=minimum,
        min_order_notional_buffer_usd=buffer,
        adjust_to_min_order=True,
    )
