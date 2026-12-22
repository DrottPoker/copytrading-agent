"""The strategy replay export, from a real database to a replayed comparison."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import WalletFill, WalletScoreSnapshot, WatchedWallet
from app.services.replay_copies import build_copy_book
from app.services.replay_history import DAY_MS, day_number, export_history, read_history
from app.services.strategy_replay import ReplayRules, compare_rules

pytestmark = pytest.mark.integration

SOURCE = "0x" + "a" * 40
UNSCORED = "0x" + "b" * 40
START = date(2026, 12, 1)
START_MS = day_number(START) * DAY_MS
HOUR_MS = 3_600_000


def fill(
    index: int,
    *,
    hour: int,
    side: str,
    start: str | None,
    price: str = "100",
    wallet: str = SOURCE,
    coin: str = "BTC",
) -> WalletFill:
    return WalletFill(
        wallet_address=wallet,
        external_fill_id=str(index),
        coin=coin,
        side=side,
        price=Decimal(price),
        size=Decimal("2"),
        timestamp_ms=START_MS + hour * HOUR_MS,
        raw_json={"startPosition": start} if start is not None else {},
    )


@pytest.mark.asyncio
async def test_the_export_holds_what_the_replay_needs(
    integration_sessionmaker: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    archived_at = datetime(2026, 12, 9, tzinfo=UTC)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                WatchedWallet(address=SOURCE, archived_at=archived_at),
                WatchedWallet(address=UNSCORED),
                *(
                    WalletScoreSnapshot(
                        wallet_address=SOURCE,
                        snapshot_date=START + timedelta(days=day),
                        score=Decimal("80"),
                        score_payload={"riskScore": "70", "currentAccountValueUsd": "2000"},
                    )
                    for day in range(3)
                ),
                fill(1, hour=1, side="buy", start="0"),
                fill(2, hour=3, side="sell", start="2"),
                fill(3, hour=30, side="buy", start="0"),
                fill(4, hour=50, side="sell", start=None, price="110"),
                fill(5, hour=2, side="buy", start="0", coin="@107"),
                fill(6, hour=2, side="buy", start="0", coin="PURR/USDC"),
                fill(7, hour=2, side="buy", start="0", wallet=UNSCORED),
            ]
        )
        await session.commit()

    path = tmp_path / "history.replay.csv.gz"
    async with integration_sessionmaker() as session:
        with path.open("wb") as output:
            await export_history(session, output)
        assert await session.scalar(text("show transaction_read_only")) == "on"

    history = read_history(path)
    assert history.fill_count == 4
    assert {coin: list(wallets) for coin, wallets in history.fills.items()} == {"BTC": [SOURCE]}
    assert history.archived_ms == {SOURCE: int(archived_at.timestamp() * 1000)}
    snapshot = history.snapshots[day_number(START)][0]
    assert (snapshot.ranks[0], snapshot.ranks[3], snapshot.account_value) == (80.0, 70.0, 2000.0)

    book = build_copy_book(history, lag_ms=0, window_days=60)
    rules = ReplayRules(sources=1, retain_rank=1, cost_bps=0)
    slow_only = ReplayRules(sources=1, retain_rank=1, cost_bps=0, min_hold_hours=3)
    report = compare_rules(book, slow_only, base_rules=rules, portfolios=1, seed=1)

    # The source had only held for 2 hours when day two began, so its next long is skipped.
    # 2 coins from 100 to 110 on a 2,000 USD account.
    assert report.base.total == pytest.approx(0.01)
    assert report.changed.total == 0
