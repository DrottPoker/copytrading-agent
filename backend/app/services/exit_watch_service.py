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

The position changes before the fills API shows the fill behind it, and a fetch
can return older fills without it. A reduced position therefore counts as
handled only once the fetch returned a fill from after the last unchanged
observation (`ExitWatchState.settle`). Until then the next pass fetches again,
a few times, before the watcher gives up and leaves the fill to the pool import.

Every poll costs info request weight, and the number of watched sources has no
limit of its own. `exit_watch_interval_seconds` therefore stretches the time
between two passes once the polls would take more than their share of the
budget, so the watch never crowds out the fill imports and scoring.
"""

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.hyperliquid_client import LIGHT_INFO_REQUEST_WEIGHT, HyperliquidClient
from app.integrations.hyperliquid_info_budget import info_budget_weight_per_minute
from app.services.copy_signal_service import (
    SourceCurrentPosition,
    dex_from_coin,
    parse_source_current_positions,
    resolve_source_current_position,
)
from app.services.paper_trading_service import open_copy_market_select

logger = logging.getLogger(__name__)

SIZE_EPSILON = Decimal("0.00000001")
# One position poll is one clearinghouseState request.
POLL_REQUEST_WEIGHT = LIGHT_INFO_REQUEST_WEIGHT
SECONDS_PER_MINUTE = 60
# Passes that fetch the fills of one exit without finding them before the
# watcher records the exit anyway.
MISSING_FILL_ATTEMPTS = 3

# What fetching the fills of a triggered source came to:
# - "done": the fills are stored, or none were expected.
# - "missing": the fetch was complete but held no fill from after the exit.
# - "incomplete": the fetch stopped at its page limit; the next one continues.
# - "failed": the fetch raised.
ExitFillCatchUp = Literal["done", "missing", "incomplete", "failed"]


@dataclass(frozen=True)
class WatchedPosition:
    side: str
    size: Decimal


# The source's position per copied coin; None when the source holds none.
SourcePositions = dict[str, WatchedPosition | None]


@dataclass(frozen=True)
class SourceObservation:
    positions: SourcePositions
    # Exchange time of the account state the positions were read from.
    observed_at_ms: int


@dataclass(frozen=True)
class ExitTrigger:
    """A watched source whose fills need fetching."""

    # Recorded once the fills are handled; until then the next pass triggers again.
    observation: SourceObservation
    # A reduced position has a fill at or after this time, the last observation
    # before the change. None for a source or market new to the watch, which
    # is caught up without a fill to wait for.
    fills_since_ms: int | None


@dataclass
class ExitWatchState:
    """The last handled observation of every watched source."""

    observations: dict[str, SourceObservation] = field(default_factory=dict)
    # Fetches per source that did not find the fills of its pending exit.
    missing_fill_attempts: dict[str, int] = field(default_factory=dict)
    # Set while the realtime slots are unknown and every source is watched.
    slots_unknown: bool = False

    def retain(self, source_wallets: Iterable[str]) -> None:
        """Forget sources that left the watch; they count as new when they return."""

        keep = set(source_wallets)
        for source_wallet in list(self.observations):
            if source_wallet not in keep:
                del self.observations[source_wallet]
        for source_wallet in list(self.missing_fill_attempts):
            if source_wallet not in keep:
                del self.missing_fill_attempts[source_wallet]

    def record(self, source_wallet: str, observation: SourceObservation) -> None:
        self.observations[source_wallet] = observation
        self.missing_fill_attempts.pop(source_wallet, None)

    def settle(self, source_wallet: str, trigger: ExitTrigger, outcome: ExitFillCatchUp) -> bool:
        """Record a triggered source once its fills are handled; False keeps the trigger.

        Missing fills are fetched again on the next passes. After
        `MISSING_FILL_ATTEMPTS` fetches the exit is recorded anyway, so a
        position that changed without a fill does not fetch forever.
        """

        if outcome in ("failed", "incomplete"):
            return False
        if outcome == "missing":
            attempts = self.missing_fill_attempts.get(source_wallet, 0) + 1
            if attempts < MISSING_FILL_ATTEMPTS:
                self.missing_fill_attempts[source_wallet] = attempts
                return False
            logger.warning(
                "exit watch found no fill for the exit wallet=%s fetches=%s since_ms=%s; "
                "the pool fill import still brings it",
                source_wallet,
                attempts,
                trigger.fills_since_ms,
            )
        self.record(source_wallet, trigger.observation)
        return True


@dataclass(frozen=True)
class ExitWatchPass:
    watched_sources: tuple[str, ...]
    # Sources whose fills need fetching before their new observation is recorded.
    triggered: dict[str, ExitTrigger]
    failed_sources: tuple[str, ...]
    # Position polls the pass sent: one per watched source and perp dex.
    poll_requests: int = 0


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

    if previous is None or any(coin not in previous for coin in current):
        return True
    return position_reduced(previous, current)


def position_reduced(previous: SourcePositions, current: SourcePositions) -> bool:
    """A watched position shrank, closed, or flipped, which only a fill does."""

    for coin, position in current.items():
        before = previous.get(coin)
        if before is None:
            # New to the watch, or the source was already flat; recovery closes
            # the copy from the source state.
            continue
        if position is None or position.side != before.side:
            return True
        if position.size < before.size - SIZE_EPSILON:
            return True
    return False


def exit_trigger(
    previous: SourceObservation | None,
    current: SourceObservation,
) -> ExitTrigger | None:
    """The fills to fetch for a source, or None while its positions are unchanged."""

    if previous is None:
        return ExitTrigger(observation=current, fills_since_ms=None)
    if not source_exit_detected(previous.positions, current.positions):
        return None
    reduced = position_reduced(previous.positions, current.positions)
    return ExitTrigger(
        observation=current,
        fills_since_ms=previous.observed_at_ms if reduced else None,
    )


def exit_fills_missing(trigger: ExitTrigger, *, latest_fill_time_ms: int | None) -> bool:
    """Whether a complete fill fetch still lacks the fill behind a reduced position.

    The fills API shows a wallet's fills in order, so once it returns a fill
    from after the last unchanged observation, every earlier one is there too.
    """

    if trigger.fills_since_ms is None:
        return False
    return latest_fill_time_ms is None or latest_fill_time_ms < trigger.fills_since_ms


def state_time_ms(payload: Any, *, fallback_ms: int) -> int:
    """The exchange time of an account state, or the time its request was sent."""

    value = payload.get("time") if isinstance(payload, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return fallback_ms
    return value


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
    requested_at_ms = int(time.time() * 1000)
    results = await asyncio.gather(
        *(client.clearinghouse_state(user=source, dex=dex or None) for source, dex in requests),
        return_exceptions=True,
    )
    positions_by_request: dict[tuple[str, str], dict[str, SourceCurrentPosition]] = {}
    # The oldest state of a source bounds when its positions were read.
    observed_at_ms: dict[str, int] = {}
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
        read_at_ms = state_time_ms(result, fallback_ms=requested_at_ms)
        observed_at_ms[source] = min(observed_at_ms.get(source, read_at_ms), read_at_ms)

    triggered: dict[str, ExitTrigger] = {}
    for source, coins in sorted(watched.items()):
        if source in failed:
            # Keep the last observation; the next pass compares against it.
            continue
        current = SourceObservation(
            positions={
                coin: watched_position(positions_by_request[(source, dex_from_coin(coin))], coin)
                for coin in coins
            },
            observed_at_ms=observed_at_ms[source],
        )
        trigger = exit_trigger(state.observations.get(source), current)
        if trigger is not None:
            triggered[source] = trigger
        else:
            state.record(source, current)
    return ExitWatchPass(
        watched_sources=tuple(sorted(watched)),
        triggered=triggered,
        failed_sources=tuple(sorted(failed)),
        poll_requests=len(requests),
    )


def exit_watch_interval_seconds(*, poll_requests: int, settings: Settings) -> float:
    """Seconds until the next pass: the configured interval, or longer to stay in budget.

    The polls of one pass may use `trading_copy_exit_watch_max_budget_share` of
    the info request budget. With more watched sources than that share covers at
    the configured interval, the passes come further apart instead.
    """

    configured = float(settings.trading_copy_exit_watch_seconds)
    allowed_weight_per_minute = (
        info_budget_weight_per_minute(settings) * settings.trading_copy_exit_watch_max_budget_share
    )
    if poll_requests <= 0 or allowed_weight_per_minute <= 0:
        return configured
    pass_weight = poll_requests * POLL_REQUEST_WEIGHT
    return max(configured, pass_weight * SECONDS_PER_MINUTE / allowed_weight_per_minute)
