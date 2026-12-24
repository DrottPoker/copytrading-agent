"""Finds profitable wallets in the fills that wallet apps route to Hyperliquid.

The files list every user of an app, also those too small or too new for the
leaderboard. They hold no account value, so the screen only picks out who is worth
an equity request, and the candidate checks decide the rest.
"""

import asyncio
import csv
import io
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta

import lz4.frame

from app.integrations.hyperliquid_builder_fills_client import (
    HyperliquidBuilderFillsClient,
    HyperliquidBuilderFillsError,
)

# A file appears a day or more after its day, so the window ends at the newest one.
MAX_PUBLISHING_DELAY_DAYS = 7


@dataclass(slots=True)
class BuilderUser:
    """One user's fills through the read apps.

    The amounts are floats: this is a first sift over millions of fills, and a
    candidate's own fills are measured exactly later.
    """

    # The app of the user's newest fill in the window.
    app: str
    last_day: date | None = None
    active_days: int = 0
    closing_fills: int = 0
    volume_usd: float = 0.0
    # Realized PnL after the app's fee and an estimated exchange fee.
    net_pnl_usd: float = 0.0

    @property
    def pnl_in_average_trades(self) -> float:
        """The profit as a multiple of the volume behind each closing fill.

        A profit of many trade sizes was earned by many modest trades. One smaller
        than a single trade mostly comes from large leveraged bets, whose accounts
        fail the drawdown limit.
        """

        if self.volume_usd <= 0:
            return 0.0
        return self.net_pnl_usd * self.closing_fills / self.volume_usd


@dataclass(frozen=True)
class BuilderFillsScreen:
    """Thresholds a user must meet over the window to become a candidate."""

    min_active_days: int
    min_closing_fills: int
    min_net_pnl_usd: float


@dataclass
class BuilderFillsWindow:
    newest_day: date
    users: dict[str, BuilderUser] = field(default_factory=dict)
    fills: int = 0
    files_by_app: dict[str, int] = field(default_factory=dict)


async def read_builder_fills(
    client: HyperliquidBuilderFillsClient,
    *,
    builders: Mapping[str, str],
    days: int,
    fee_rate: float,
    today: date,
) -> BuilderFillsWindow | None:
    """Sum the newest published days per user, or None when nothing is published.

    One day is held in memory at a time, and parsed in a thread so the other jobs
    of the worker keep running.
    """

    async def download(day: date) -> dict[str, bytes]:
        payloads = await asyncio.gather(
            *(client.get_day(address, day) for address in builders.values())
        )
        return {
            app: payload
            for app, payload in zip(builders, payloads, strict=True)
            if payload is not None
        }

    for delay in range(1, MAX_PUBLISHING_DELAY_DAYS + 1):
        newest_day = today - timedelta(days=delay)
        payloads = await download(newest_day)
        if payloads:
            break
    else:
        return None

    window = BuilderFillsWindow(
        newest_day=newest_day,
        files_by_app=dict.fromkeys(builders, 0),
    )
    for age in range(days):
        day = newest_day - timedelta(days=age)
        if age > 0:
            payloads = await download(day)
        await asyncio.to_thread(add_day, window, payloads, day=day, fee_rate=fee_rate)
    return window


def add_day(
    window: BuilderFillsWindow,
    payloads: Mapping[str, bytes],
    *,
    day: date,
    fee_rate: float,
) -> None:
    for app, payload in payloads.items():
        try:
            window.fills += add_fills(window.users, payload, app=app, day=day, fee_rate=fee_rate)
        except (EOFError, IndexError, RuntimeError, ValueError) as exc:
            raise HyperliquidBuilderFillsError(
                f"Could not read the {app} fills of {day}: {exc}"
            ) from exc
        window.files_by_app[app] += 1


def add_fills(
    users: dict[str, BuilderUser],
    payload: bytes,
    *,
    app: str,
    day: date,
    fee_rate: float,
) -> int:
    """Add one compressed file to the users' sums and return its number of perp fills."""

    count = 0
    with (
        lz4.frame.open(io.BytesIO(payload), mode="rb") as compressed,
        io.TextIOWrapper(compressed, encoding="utf-8", newline="") as text,
    ):
        rows = csv.reader(text)
        header = next(rows, None)
        if header is None:
            return 0
        # A renamed or removed column raises ValueError instead of misreading the file.
        user_at, coin_at, price_at, size_at, pnl_at, fee_at = (
            header.index(name) for name in ("user", "coin", "px", "sz", "closed_pnl", "builder_fee")
        )
        for row in rows:
            if not is_perp(row[coin_at]):
                continue
            count += 1
            address = row[user_at].lower()
            user = users.get(address)
            if user is None:
                user = users[address] = BuilderUser(app=app)
            if user.last_day != day:
                user.last_day = day
                user.active_days += 1
            volume = float(row[price_at]) * float(row[size_at])
            closed_pnl = float(row[pnl_at] or 0)
            user.volume_usd += volume
            user.net_pnl_usd += closed_pnl - volume * fee_rate - float(row[fee_at] or 0)
            if closed_pnl:
                user.closing_fills += 1
    return count


def is_perp(coin: str) -> bool:
    """Spot pairs are named @1 or PURR/USDC and outcome markets #1."""

    return bool(coin) and coin[0] not in "@#" and "/" not in coin


def screen_builder_users(
    users: Mapping[str, BuilderUser],
    *,
    screen: BuilderFillsScreen,
) -> list[tuple[str, BuilderUser]]:
    """Users that meet the screen, those with the most modest trades first."""

    matches = [
        (address, user)
        for address, user in users.items()
        if user.active_days >= screen.min_active_days
        and user.closing_fills >= screen.min_closing_fills
        and user.net_pnl_usd >= screen.min_net_pnl_usd
    ]
    # The address makes the order the same in every run.
    matches.sort(key=lambda match: (-match[1].pnl_in_average_trades, match[0]))
    return matches
