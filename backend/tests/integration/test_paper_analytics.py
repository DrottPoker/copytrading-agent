"""Paper analytics for one account and period on a real database."""

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    PaperCopyAllocation,
    PaperCopyFill,
    PaperPosition,
    PaperTradingAccount,
    SourceTrade,
    WatchedWallet,
)
from app.services.analytics_service import get_analytics

pytestmark = pytest.mark.integration

ACCOUNT = "paper_analytics"
OTHER_ACCOUNT = "paper_other"
SOURCE_A = "0x" + "a" * 40
SOURCE_B = "0x" + "b" * 40
RESET_AT = datetime(2026, 11, 20, 12, tzinfo=UTC)
MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "app/db/migrations/versions/b2d4f6a8c0e1_record_paper_fill_planned_action.py"
)


def settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def at(minutes: int) -> datetime:
    return RESET_AT + timedelta(minutes=minutes)


def ms(minutes: int) -> int:
    return int(at(minutes).timestamp() * 1000)


def account(key: str, **overrides: Any) -> PaperTradingAccount:
    values: dict[str, Any] = {
        "key": key,
        "label": key.replace("_", " ").title(),
        "starting_balance_usd": Decimal("1000"),
        "cash_balance_usd": Decimal("1000"),
        "equity_usd": Decimal("1000"),
        "realized_pnl_usd": Decimal("0"),
        "fee_usd": Decimal("0"),
        "enabled": False,
    }
    values.update(overrides)
    return PaperTradingAccount(**values)


def allocation(source: str, *, active: bool) -> PaperCopyAllocation:
    return PaperCopyAllocation(
        account_key=ACCOUNT,
        source_wallet=source,
        rank=1,
        allocation_pct=Decimal("0.1"),
        allocation_usd=Decimal("100"),
        max_total_allocation_pct=Decimal("1"),
        active=active,
    )


def fill(
    action: str,
    planned_action: str | None,
    *,
    minutes: int,
    coin: str,
    source: str = SOURCE_A,
    side: str = "long",
    reason: str | None = None,
    realized: str = "0",
    fee: str = "0",
    fill_id: str | None = None,
    account_key: str = ACCOUNT,
) -> PaperCopyFill:
    return PaperCopyFill(
        account_key=account_key,
        source_wallet=source,
        source_fill_id=fill_id or f"{coin}-{action}-{minutes}",
        sequence_index=0,
        coin=coin,
        action=action,
        planned_action=planned_action,
        side=side,
        size=Decimal("1"),
        notional_usd=Decimal("100"),
        leverage=Decimal("5"),
        margin_usd=Decimal("20"),
        fee_usd=Decimal(fee),
        realized_pnl_usd=Decimal(realized),
        skipped_reason=reason,
        filled_at=at(minutes),
    )


def source_trade(source: str, coin: str, *, opened: int, side: str = "long") -> SourceTrade:
    return SourceTrade(
        trade_key=f"{source}:{coin}:{side}:{ms(opened)}:0:0",
        wallet_address=source,
        coin=coin,
        side=side,
        status="open",
        opened_at_ms=ms(opened),
        entry_size=Decimal("1"),
        closed_size=Decimal("0"),
        remaining_size=Decimal("1"),
        entry_notional_usd=Decimal("100"),
        close_notional_usd=Decimal("0"),
        realized_pnl_usd=Decimal("0"),
        fee_usd=Decimal("0"),
        net_pnl_usd=Decimal("0"),
        entry_fill_count=1,
        close_fill_count=0,
    )


async def seed(session: AsyncSession) -> None:
    session.add_all(
        [
            WatchedWallet(address=SOURCE_A, label="Source A", enabled=True),
            WatchedWallet(address=SOURCE_B, label="Source B", enabled=True),
            # The other account is older, so it comes first although its key sorts last.
            account(ACCOUNT, balance_reset_at=RESET_AT, created_at=RESET_AT - timedelta(days=30)),
            account(OTHER_ACCOUNT, created_at=RESET_AT - timedelta(days=60)),
        ]
    )
    await session.flush()
    session.add_all(
        [
            allocation(SOURCE_A, active=True),
            allocation(SOURCE_B, active=False),
            # Before the reset: only all history counts it.
            source_trade(SOURCE_A, "AVAX", opened=-60),
            fill("open", "open", minutes=-60, coin="AVAX"),
            fill("close", "close", minutes=-30, coin="AVAX", realized="100"),
            # Source A: a copied BTC trade, a late ETH entry, a SOL entry while the
            # source was retained, and a DOGE copy recovery closed.
            source_trade(SOURCE_A, "BTC", opened=10),
            fill("open", "open", minutes=10, coin="BTC", fee="0.5"),
            fill("close", "close", minutes=70, coin="BTC", realized="30", fee="0.5"),
            source_trade(SOURCE_A, "ETH", opened=100),
            fill("skip", "open", minutes=100, coin="ETH", reason="source_fill_too_old"),
            fill("skip", "close", minutes=150, coin="ETH", reason="no_matching_paper_position"),
            source_trade(SOURCE_A, "SOL", opened=200, side="short"),
            fill(
                "skip",
                "open",
                minutes=200,
                coin="SOL",
                side="short",
                reason="retained_source_new_position_blocked",
            ),
            source_trade(SOURCE_A, "DOGE", opened=400),
            fill("open", "open", minutes=400, coin="DOGE", fee="0.5"),
            fill(
                "close",
                "close",
                minutes=460,
                coin="DOGE",
                realized="-10",
                fee="0.5",
                fill_id="reconcile-close:doge",
            ),
            # Source B: an entry on a position it held before it was followed, an
            # ETH copy still open, and a SOL short that lost.
            source_trade(SOURCE_B, "BTC", opened=20),
            fill(
                "skip",
                "open",
                minutes=20,
                coin="BTC",
                source=SOURCE_B,
                reason="preexisting_source_position",
            ),
            source_trade(SOURCE_B, "ETH", opened=30),
            fill("open", "open", minutes=30, coin="ETH", source=SOURCE_B),
            source_trade(SOURCE_B, "SOL", opened=500, side="short"),
            fill("open", "open", minutes=500, coin="SOL", source=SOURCE_B, side="short"),
            fill(
                "close",
                "close",
                minutes=560,
                coin="SOL",
                source=SOURCE_B,
                side="short",
                realized="-5",
                fee="0.4",
            ),
            PaperPosition(
                account_key=ACCOUNT,
                source_wallet=SOURCE_B,
                coin="ETH",
                side="long",
                size=Decimal("1"),
                entry_price=Decimal("100"),
                notional_usd=Decimal("100"),
                leverage=Decimal("5"),
                margin_usd=Decimal("20"),
                opened_at=at(30),
            ),
            # Another account copying the same source never blends in.
            fill("open", "open", minutes=100, coin="ETH", account_key=OTHER_ACCOUNT),
            fill("skip", "open", minutes=10, coin="BTC", account_key=OTHER_ACCOUNT, reason="x"),
        ]
    )
    await session.commit()


@pytest.mark.asyncio
async def test_paper_analytics_describe_one_account_since_its_reset(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session)
        analytics = await get_analytics(
            session,
            settings=settings(),
            account_key=ACCOUNT,
            include_market_prices=False,
        )

    assert analytics.scope.account_key == ACCOUNT
    assert analytics.scope.period == "reset"
    assert analytics.scope.since == RESET_AT
    assert [item.key for item in analytics.scope.accounts] == [OTHER_ACCOUNT, ACCOUNT]
    paper = analytics.paper
    assert paper is not None
    assert paper.followed_source_count == 1
    assert (paper.open_position_count, paper.open_source_count) == (1, 1)

    copying = paper.copying
    assert copying.entries.model_dump() == {
        "copied": 4,
        "missed": 1,
        "blocked": 2,
        "nothing_to_copy": 0,
    }
    assert copying.exits.model_dump() == {
        "copied": 2,
        "missed": 0,
        "blocked": 0,
        "nothing_to_copy": 1,
    }
    assert copying.recovery_close_count == 1
    assert copying.missed_entry_rate_pct == Decimal("0.2")
    # Followed: A's BTC, ETH, and DOGE (SOL came while A was retained) and all of B's.
    assert (copying.followed_trade_count, copying.captured_trade_count) == (6, 4)

    results = paper.results
    # BTC 29, DOGE -11, SOL -5.4; the AVAX trade closed before the reset.
    assert results.closed_trade_count == 3
    assert results.closed_net_pnl_usd == Decimal("12.6")
    assert results.best_source_wallet == SOURCE_A
    assert results.best_source_label == "Source A"
    assert results.net_without_best_source_usd == Decimal("-5.4")
    assert results.median_source_net_pnl_usd == Decimal("6.3")
    assert (results.short_trade_count, results.short_net_pnl_usd) == (1, Decimal("-5.4"))
    assert results.worst_trade_usd == Decimal("-11")
    # Without prices the open position keeps the values with open positions unknown.
    assert results.unpriced_open_position_count == 1
    assert results.worst_trade_with_open_usd is None

    rows = {row.source_wallet: row for row in paper.sources}
    assert (rows[SOURCE_A].followed_trade_count, rows[SOURCE_A].captured_trade_count) == (3, 2)
    assert rows[SOURCE_A].missed_entry_count == 1
    assert rows[SOURCE_A].blocked_entry_count == 1
    assert (rows[SOURCE_B].followed_trade_count, rows[SOURCE_B].captured_trade_count) == (3, 2)
    assert rows[SOURCE_B].open_position_count == 1
    assert [(row.reason, row.intent, row.outcome) for row in paper.skip_reasons] == [
        ("source_fill_too_old", "entry", "missed"),
        ("preexisting_source_position", "entry", "blocked"),
        ("retained_source_new_position_blocked", "entry", "blocked"),
        ("no_matching_paper_position", "exit", "nothing_to_copy"),
    ]


@pytest.mark.asyncio
async def test_all_history_includes_what_came_before_the_reset(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session)
        analytics = await get_analytics(
            session,
            settings=settings(),
            account_key=ACCOUNT,
            period="all",
            include_market_prices=False,
        )

    assert analytics.scope.since is None
    assert analytics.paper is not None
    assert analytics.paper.copying.entries.copied == 5
    assert analytics.paper.copying.captured_trade_count == 5
    assert analytics.paper.results.closed_trade_count == 4
    assert analytics.paper.results.closed_net_pnl_usd == Decimal("112.6")


@pytest.mark.asyncio
async def test_an_unknown_account_falls_back_to_the_oldest_one(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session)
        analytics = await get_analytics(
            session,
            settings=settings(),
            account_key="deleted_account",
            period="7d",
            include_market_prices=False,
        )

    assert analytics.scope.account_key == OTHER_ACCOUNT
    assert analytics.scope.period == "7d"


@pytest.mark.asyncio
async def test_without_paper_accounts_there_are_no_paper_sections(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        analytics = await get_analytics(session, settings=settings(), include_market_prices=False)

    assert analytics.scope.account_key is None
    assert analytics.scope.accounts == []
    assert analytics.paper is None


def skip_row(fill_id: str, direction: str | None, **overrides: Any) -> PaperCopyFill:
    values: dict[str, Any] = {
        "account_key": ACCOUNT,
        "source_wallet": SOURCE_A,
        "source_fill_id": fill_id,
        "sequence_index": 0,
        "coin": "BTC",
        "action": "skip",
        "side": "long",
        "skipped_reason": "no_matching_paper_position",
        "filled_at": at(0),
        "raw_payload": (
            {"sourceFill": {"rawJson": {"dir": direction}}} if direction is not None else None
        ),
    }
    values.update(overrides)
    return PaperCopyFill(**values)


@pytest.mark.asyncio
async def test_the_migration_recovers_the_plan_of_earlier_fills(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    spec = importlib.util.spec_from_file_location("planned_action_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async with integration_sessionmaker() as session:
        session.add(account(ACCOUNT))
        await session.flush()
        session.add_all(
            [
                skip_row("add", None, action="add", skipped_reason=None),
                skip_row("reduce", None, action="reduce", skipped_reason=None),
                skip_row("open-short", "Open Short", skipped_reason="source_fill_too_old"),
                skip_row("close-long", "Close Long"),
                skip_row("flip", "Long > Short"),
                skip_row("flip", "Long > Short", sequence_index=1, skipped_reason="x"),
                skip_row("liquidated", "Liquidated Isolated Long"),
                skip_row(
                    "dust",
                    "Spot Dust Conversion",
                    skipped_reason="unsupported_source_fill_direction",
                ),
                skip_row("no-payload", None),
                skip_row("paper-liquidation", None, action="liquidation", skipped_reason=None),
            ]
        )
        await session.commit()
        await session.execute(text(migration.BACKFILL_PLANNED_ACTION_SQL))
        await session.commit()
        rows = (
            await session.execute(
                select(
                    PaperCopyFill.source_fill_id,
                    PaperCopyFill.sequence_index,
                    PaperCopyFill.planned_action,
                )
            )
        ).all()

    planned = {(row.source_fill_id, row.sequence_index): row.planned_action for row in rows}
    assert planned == {
        ("add", 0): "open",
        ("reduce", 0): "close",
        ("open-short", 0): "open",
        ("close-long", 0): "close",
        ("flip", 0): "flip_close",
        ("flip", 1): "flip_open",
        ("liquidated", 0): "close",
        ("dust", 0): None,
        ("no-payload", 0): None,
        ("paper-liquidation", 0): None,
    }
