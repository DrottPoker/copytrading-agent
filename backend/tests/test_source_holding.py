"""The typical holding time that scoring stores and the strategy replay recomputes."""

from decimal import Decimal

from app.services.source_holding import source_typical_hold_hours, typical_hold_ms
from app.services.source_trade_reconstruction_service import (
    ReconstructedSourceTrade,
    ReconstructedWalletTrades,
)

HOUR_MS = 3_600_000
AS_OF_MS = 100 * HOUR_MS


def trade(
    opened_hour: int, closed_hour: int | None, *, notional: str = "100"
) -> ReconstructedSourceTrade:
    closed = closed_hour is not None
    return ReconstructedSourceTrade(
        id=f"{opened_hour}-{closed_hour}",
        wallet_address="0xsource",
        coin="BTC",
        side="long",
        status="closed" if closed else "open",
        opened_at_ms=opened_hour * HOUR_MS,
        closed_at_ms=closed_hour * HOUR_MS if closed_hour is not None else None,
        duration_ms=(closed_hour - opened_hour) * HOUR_MS if closed_hour is not None else None,
        entry_size=Decimal("1"),
        closed_size=Decimal("1") if closed else Decimal("0"),
        remaining_size=Decimal("0") if closed else Decimal("1"),
        entry_notional_usd=Decimal(notional),
        close_notional_usd=Decimal("0"),
        average_entry_price=None,
        average_exit_price=None,
        realized_pnl_usd=Decimal("0"),
        fee_usd=Decimal("0"),
        net_pnl_usd=Decimal("0"),
        entry_fill_count=1,
        close_fill_count=1 if closed else 0,
    )


def wallet(*items: ReconstructedSourceTrade) -> ReconstructedWalletTrades:
    return ReconstructedWalletTrades(wallet_address="0xsource", items=list(items))


def test_the_money_decides_and_not_the_number_of_positions() -> None:
    many_small_and_one_large = [(5, 1.0)] * 50 + [(900, 100.0)]

    assert typical_hold_ms(many_small_and_one_large) == 900
    assert typical_hold_ms([(5, 1.0), (10, 1.0), (900, 1.0)]) == 10


def test_an_exact_half_counts_as_held_that_long() -> None:
    assert typical_hold_ms([(1, Decimal("50")), (9, Decimal("50"))]) == 1


def test_nothing_sized_has_no_typical_holding_time() -> None:
    assert typical_hold_ms([]) is None
    assert typical_hold_ms([(10, 0.0), (-1, 5.0)]) is None
    assert source_typical_hold_hours(wallet(), as_of_ms=AS_OF_MS) is None


def test_an_open_trade_counts_its_age_so_far() -> None:
    trades = wallet(trade(0, 2), trade(60, None, notional="300"))

    assert source_typical_hold_hours(trades, as_of_ms=AS_OF_MS) == Decimal("40.0000")


def test_trades_after_the_moment_are_unknown() -> None:
    trades = wallet(trade(0, 2), trade(90, 101, notional="900"), trade(100, None, notional="900"))

    assert source_typical_hold_hours(trades, as_of_ms=AS_OF_MS) == Decimal("2.0000")
