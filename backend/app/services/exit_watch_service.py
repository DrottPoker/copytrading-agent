"""Follow the exits of copy sources that hold copies but no realtime slot.

Realtime slots go to the copy candidates first (`select_realtime_slot_sources`).
A retained source keeps its copied positions reduce only, and without a
userFills subscription its exits would only arrive with the next pool fill
import. The exit watcher polls the source positions behind the copied markets.
When one shrinks, closes, or flips, or when a source is first watched, the
caller fetches the missing fills over REST, so copy recovery follows the exit
for paper and live alike.

A close and a reopen to at least the old size between two polls looks like an
unchanged position. The pool fill import still brings that close, a few
minutes later instead of seconds.
"""

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.copy_signal_service import (
    SourceCurrentPosition,
    dex_from_coin,
    parse_source_current_positions,
    resolve_source_current_position,
)
from app.services.paper_trading_service import open_copy_market_select

logger = logging.getLogger(__name__)

SIZE_EPSILON = Decimal("0.00000001")


@dataclass(frozen=True)
class WatchedPosition:
    side: str
    size: Decimal


# The source's position per copied coin; None when the source holds none.
SourcePositions = dict[str, WatchedPosition | None]


@dataclass
class ExitWatchState:
    """The last handled observation of every watched source."""

    observations: dict[str, SourcePositions] = field(default_factory=dict)

    def retain(self, source_wallets: Iterable[str]) -> None:
        """Forget sources that left the watch; they count as new when they return."""

        keep = set(source_wallets)
        for source_wallet in list(self.observations):
            if source_wallet not in keep:
                del self.observations[source_wallet]

    def record(self, source_wallet: str, positions: SourcePositions) -> None:
        self.observations[source_wallet] = positions


@dataclass(frozen=True)
class ExitWatchPass:
    watched_sources: tuple[str, ...]
    # Sources whose exits need their fills fetched, with the observation to
    # record once that is done. Until then the next pass sees the change again.
    triggered: dict[str, SourcePositions]
    failed_sources: tuple[str, ...]


async def load_exit_watch_markets(
    session: AsyncSession,
    *,
    excluded_sources: Iterable[str] = (),
) -> dict[str, set[str]]:
    """Copied coins per source with open paper or live exposure."""

    excluded = {source.lower() for source in excluded_sources}
    markets = open_copy_market_select().subquery("exit_watch_markets")
    result = await session.execute(select(markets.c.source_wallet, markets.c.coin).distinct())
    markets_by_source: dict[str, set[str]] = {}
    for source_wallet, coin in result.all():
        source = str(source_wallet or "").lower()
        if not source or not coin or source in excluded:
            continue
        markets_by_source.setdefault(source, set()).add(str(coin))
    return markets_by_source


def watched_position(
    positions_by_coin: dict[str, SourceCurrentPosition],
    coin: str,
) -> WatchedPosition | None:
    position = resolve_source_current_position(positions_by_coin, coin)
    if position is None:
        return None
    return WatchedPosition(side=position.side, size=position.size)


def source_exit_detected(previous: SourcePositions | None, current: SourcePositions) -> bool:
    """A source or copied market new to the watch, or a position that shrank, closed, or flipped."""

    if previous is None:
        return True
    for coin, position in current.items():
        if coin not in previous:
            return True
        before = previous[coin]
        if before is None:
            # The source was already flat; recovery closes the copy from the source state.
            continue
        if position is None or position.side != before.side:
            return True
        if position.size < before.size - SIZE_EPSILON:
            return True
    return False


async def watch_source_exits(
    *,
    client: HyperliquidClient,
    state: ExitWatchState,
    markets_by_source: Mapping[str, Iterable[str]],
) -> ExitWatchPass:
    """Poll every watched source once and report the ones that exited."""

    watched = {
        source.lower(): sorted(set(coins))
        for source, coins in markets_by_source.items()
        if source and coins
    }
    state.retain(watched)
    requests = [
        (source, dex)
        for source, coins in sorted(watched.items())
        for dex in sorted({dex_from_coin(coin) for coin in coins})
    ]
    results = await asyncio.gather(
        *(client.clearinghouse_state(user=source, dex=dex or None) for source, dex in requests),
        return_exceptions=True,
    )
    positions_by_request: dict[tuple[str, str], dict[str, SourceCurrentPosition]] = {}
    failed: set[str] = set()
    for (source, dex), result in zip(requests, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            logger.warning(
                "exit watch position fetch failed wallet=%s dex=%s error=%s",
                source,
                dex or "default",
                result,
            )
            failed.add(source)
            continue
        positions_by_request[(source, dex)] = parse_source_current_positions(result)

    triggered: dict[str, SourcePositions] = {}
    for source, coins in sorted(watched.items()):
        if source in failed:
            # Keep the last observation; the next pass compares against it.
            continue
        current: SourcePositions = {
            coin: watched_position(positions_by_request[(source, dex_from_coin(coin))], coin)
            for coin in coins
        }
        if source_exit_detected(state.observations.get(source), current):
            triggered[source] = current
        else:
            state.record(source, current)
    return ExitWatchPass(
        watched_sources=tuple(sorted(watched)),
        triggered=triggered,
        failed_sources=tuple(sorted(failed)),
    )
