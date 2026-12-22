"""How long a source typically holds a position, the one definition scoring and replay share."""

from collections.abc import Iterable
from decimal import Decimal

from app.services.source_trade_reconstruction_service import ReconstructedWalletTrades

MS_PER_HOUR = Decimal(3_600_000)
HOURS_QUANT = Decimal("0.0001")


def typical_hold_ms[NumberT: (Decimal, float)](
    holds: Iterable[tuple[int, NumberT]],
) -> int | None:
    """Median holding time weighted by entry notional; None without a sized position.

    Half of the money a source put at work was held at least this long, so many
    small quick trades cannot hide a slow strategy, or the other way around.
    """

    ordered = sorted((held_ms, weight) for held_ms, weight in holds if held_ms >= 0 and weight > 0)
    if not ordered:
        return None
    total = sum(weight for _, weight in ordered)
    covered = total - total
    for held_ms, weight in ordered:
        covered += weight
        if covered * 2 >= total:
            return held_ms
    return ordered[-1][0]


def source_typical_hold_hours(
    trades: ReconstructedWalletTrades, *, as_of_ms: int
) -> Decimal | None:
    """Typical holding time of a wallet's trades known at ``as_of_ms``.

    A closed trade counts its duration, an open one its age so far.
    """

    held = typical_hold_ms(
        (
            (trade.closed_at_ms if trade.closed_at_ms is not None else as_of_ms)
            - trade.opened_at_ms,
            trade.entry_notional_usd,
        )
        for trade in trades.items
        if trade.opened_at_ms < as_of_ms
        and (trade.closed_at_ms is None or trade.closed_at_ms <= as_of_ms)
    )
    return (Decimal(held) / MS_PER_HOUR).quantize(HOURS_QUANT) if held is not None else None
