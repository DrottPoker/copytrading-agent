"""Account and source loss limits shared by paper and live.

Kept free of service imports so both engines, including the live trading
service, can use the same rules without import cycles.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings

ZERO = Decimal("0")
ONE = Decimal("1")

DAILY_LOSS_RULE = "max_daily_loss"
WEEKLY_LOSS_RULE = "max_weekly_loss"
DRAWDOWN_RULE = "max_drawdown"

# Account column that holds the restart of each rule's measurement.
LOSS_RULE_RESET_COLUMNS = {
    DAILY_LOSS_RULE: "daily_loss_reset_at",
    WEEKLY_LOSS_RULE: "weekly_loss_reset_at",
    DRAWDOWN_RULE: "drawdown_reset_at",
}


@dataclass(frozen=True)
class AccountLossState:
    daily_loss_pct: Decimal
    weekly_loss_pct: Decimal
    drawdown_pct: Decimal


@dataclass(frozen=True)
class AccountLossBreach:
    rule: str
    label: str
    observed: Decimal
    limit: Decimal
    # A latching breach leaves the account exit-only until someone starts it.
    # The rolling 24 hour limit only pauses entries and lifts by itself.
    latching: bool = True


@dataclass(frozen=True)
class LossLimitWindows:
    """Where each loss limit starts measuring; None is the whole history.

    Every rule has its own restart, so starting an account again after one
    breached limit leaves the other limits measuring what they measured.
    """

    daily_since: datetime | None = None
    weekly_since: datetime | None = None
    drawdown_since: datetime | None = None


def loss_limit_windows(account: Any) -> LossLimitWindows:
    return LossLimitWindows(
        daily_since=account.daily_loss_reset_at,
        weekly_since=account.weekly_loss_reset_at,
        drawdown_since=account.drawdown_reset_at,
    )


def source_loss_limit_usd(*, equity_usd: Decimal, settings: Settings) -> Decimal | None:
    """Loss on one source that stops new entries from it, or None when disabled."""

    if settings.live_trading_max_source_loss_pct <= ZERO:
        return None
    return settings.live_trading_max_source_loss_pct * equity_usd


def account_loss_breaches(
    state: AccountLossState | None,
    *,
    settings: Settings,
) -> list[AccountLossBreach]:
    """Every breached account loss limit, the latching ones first."""

    if state is None:
        return []
    return [
        AccountLossBreach(rule=rule, label=label, observed=observed, limit=limit, latching=latching)
        for rule, label, observed, limit, latching in (
            (
                WEEKLY_LOSS_RULE,
                "rolling 7 day loss",
                state.weekly_loss_pct,
                settings.live_trading_max_weekly_loss_pct,
                True,
            ),
            (
                DRAWDOWN_RULE,
                "drawdown from peak",
                state.drawdown_pct,
                settings.live_trading_max_drawdown_pct,
                True,
            ),
            (
                DAILY_LOSS_RULE,
                "rolling 24 hour loss",
                state.daily_loss_pct,
                settings.live_trading_max_daily_loss_pct,
                False,
            ),
        )
        if limit > ZERO and observed >= limit
    ]


def account_loss_breach(
    state: AccountLossState | None,
    *,
    settings: Settings,
) -> AccountLossBreach | None:
    """The breach that decides the account's state: a latching one before the pause."""

    breaches = account_loss_breaches(state, settings=settings)
    return breaches[0] if breaches else None


HARD_STOP_RULE = "hard_stop_drawdown"


def hard_stop_breached(state: AccountLossState | None, *, settings: Settings) -> bool:
    """Drawdown from the peak reached the level that closes every position.

    The loss limits only stop new entries and leave open positions to the
    sources' own exits. The hard stop is the last line behind them. It is off
    while the setting is 0.
    """

    limit = settings.live_trading_hard_stop_drawdown_pct
    return state is not None and limit > ZERO and state.drawdown_pct >= limit


def restart_breached_loss_limits(
    account: Any,
    state: AccountLossState | None,
    *,
    settings: Settings,
    now: datetime,
) -> list[dict[str, str]]:
    """Restart the measurement of every limit that is breached right now.

    Starting a breached account is the operator's review of that loss, so the
    breached limit measures from the start. A limit inside its bound keeps its
    window and its peak: restarting after a rolling 24 hour loss must not hide
    that loss from the 7 day limit or the drawdown limit. Returns one entry per
    restarted rule.
    """

    restarted = [
        {"rule": breach.rule, "observed": str(breach.observed), "limit": str(breach.limit)}
        for breach in account_loss_breaches(state, settings=settings)
    ]
    if (
        state is not None
        and hard_stop_breached(state, settings=settings)
        and all(entry["rule"] != DRAWDOWN_RULE for entry in restarted)
    ):
        # The hard stop measures the same drawdown; without a restart it would
        # close the account again at once.
        restarted.append(
            {
                "rule": DRAWDOWN_RULE,
                "observed": str(state.drawdown_pct),
                "limit": str(settings.live_trading_hard_stop_drawdown_pct),
            }
        )
    for entry in restarted:
        setattr(account, LOSS_RULE_RESET_COLUMNS[entry["rule"]], now)
    return restarted


def performance_loss_pct(current_index: Decimal, reference_index: Decimal) -> Decimal:
    if reference_index <= ZERO:
        return ZERO
    return max(ONE - current_index / reference_index, ZERO)


@dataclass(frozen=True)
class LossReferences:
    peak: Decimal | None
    daily: Decimal | None
    weekly: Decimal | None
    as_of: datetime
    valid_until: datetime | None

    def at(self, current: Decimal, stored_peak: Decimal | None) -> AccountLossState:
        peak = max(Decimal(self.peak or ZERO), stored_peak or ZERO)
        return AccountLossState(
            daily_loss_pct=performance_loss_pct(current, Decimal(self.daily or ZERO)),
            weekly_loss_pct=performance_loss_pct(current, Decimal(self.weekly or ZERO)),
            drawdown_pct=performance_loss_pct(current, peak),
        )


async def loss_state_from_series(
    session: AsyncSession,
    *,
    value_column: Any,
    recorded_at_column: Any,
    scope: list[Any],
    now: datetime,
    windows: LossLimitWindows,
    stored_peak: Decimal | None = None,
    current_value: Decimal | None = None,
) -> AccountLossState | None:
    """Rolling losses and drawdown of one account's performance series.

    A rolling loss compares the latest value with the value at the start of
    the window. A window that starts before the series, or before the rule's
    restart, uses the first value from then on. A rule with no value since its
    restart reports no loss. ``stored_peak`` is a peak kept outside the series,
    for a series whose old rows are pruned. Returns None for an empty series.
    """

    latest = current_value
    if latest is None:
        latest = await session.scalar(
            select(value_column).where(*scope).order_by(recorded_at_column.desc()).limit(1)
        )
    if latest is None:
        return None
    references = await load_loss_references(
        session,
        value_column=value_column,
        recorded_at_column=recorded_at_column,
        scope=scope,
        now=now,
        windows=windows,
    )
    return references.at(Decimal(latest), stored_peak)


async def load_loss_references(
    session: AsyncSession,
    *,
    value_column: Any,
    recorded_at_column: Any,
    scope: list[Any],
    now: datetime,
    windows: LossLimitWindows,
    track_boundaries: bool = False,
) -> LossReferences:
    """Load historical anchors, optionally including when a window next moves."""

    def since_scope(since: datetime | None) -> list[Any]:
        return scope if since is None else [*scope, recorded_at_column >= since]

    def reference(window: timedelta, since: datetime | None) -> Any:
        in_scope = since_scope(since)
        previous = (
            select(value_column)
            .where(*in_scope, recorded_at_column <= now - window)
            .order_by(recorded_at_column.desc())
            .limit(1)
        )
        first = select(value_column).where(*in_scope).order_by(recorded_at_column.asc()).limit(1)
        return func.coalesce(previous.scalar_subquery(), first.scalar_subquery())

    boundaries = []
    if track_boundaries:
        for days, since in ((1, windows.daily_since), (7, windows.weekly_since)):
            boundaries.append(
                select(func.min(recorded_at_column))
                .where(*since_scope(since), recorded_at_column > now - timedelta(days=days))
                .scalar_subquery()
            )
    # One statement keeps the references and their boundaries on the same snapshot.
    peak, daily, weekly, *changes = (
        await session.execute(
            select(
                select(func.max(value_column))
                .where(*since_scope(windows.drawdown_since))
                .scalar_subquery(),
                reference(timedelta(days=1), windows.daily_since),
                reference(timedelta(days=7), windows.weekly_since),
                *boundaries,
            )
        )
    ).one()
    until = min(
        (
            stamp + timedelta(days=days)
            for stamp, days in zip(changes, (1, 7), strict=False)
            if stamp is not None
        ),
        default=None,
    )
    return LossReferences(peak, daily, weekly, now, until)
