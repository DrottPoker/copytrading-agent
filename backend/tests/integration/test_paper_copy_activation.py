"""A paper account copies a source from its start on, like a live account."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import PaperTradingAccountConfig, Settings
from app.db.models import (
    PaperCopyFill,
    PaperFundingPayment,
    PaperPosition,
    PaperRecoveryCursor,
    PaperTradingAccount,
    WalletFill,
    WatchedWallet,
)
from app.services import paper_trading_service
from app.services.copy_signal_service import (
    ExecutionMarketPrices,
    SourceAccountState,
    SourceCurrentPosition,
    SourceFillPart,
    plan_source_fill,
)
from app.services.copy_types import CopyBatchResult, CopySourceAllocation
from app.services.paper_execution_simulator import parse_order_book
from app.services.paper_recovery import (
    begin_turn,
    pending_exits,
    recovery_health,
    recovery_sources,
    stage_page,
)
from app.services.paper_risk_service import apply_account_fee, apply_account_funding
from app.services.paper_trading_service import (
    PaperFillScope,
    lock_paper_accounts_for_source_copy,
    lock_paper_source_mutation,
    paper_fill_copy_scope,
    process_paper_copy_fills,
    process_paper_copy_recovery,
    reset_paper_trading_account_balance,
    set_paper_trading_account_enabled,
    sync_paper_trading_accounts,
)

pytestmark = pytest.mark.integration

ACCOUNT = "paper_activation"
SOURCE = "0x" + "7" * 40
# The account was started here; the source traded before and after.
STARTED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
BEFORE = STARTED_AT - timedelta(hours=6)
AFTER = STARTED_AT + timedelta(minutes=5)
PRICES = ExecutionMarketPrices(prices={"BTC": Decimal("100")}, sources={"BTC": "test"})


def settings(**overrides: object) -> Settings:
    values: dict = {
        "_env_file": None,
        "paper_copy_slippage_bps": Decimal("0"),
        "paper_copy_latency_ms": 0,
        "paper_copy_fee_rate": Decimal("0"),
        "live_trading_limit_slippage_bps": Decimal("20"),
    }
    values.update(overrides)
    return Settings(**values)


def account(**overrides: object) -> PaperTradingAccount:
    values: dict = {
        "key": ACCOUNT,
        "label": "Paper activation",
        "starting_balance_usd": Decimal("1000"),
        "cash_balance_usd": Decimal("1000"),
        "equity_usd": Decimal("1000"),
        "realized_pnl_usd": Decimal("0"),
        "fee_usd": Decimal("0"),
        "enabled": True,
        "copy_started_at": STARTED_AT,
    }
    values.update(overrides)
    return PaperTradingAccount(**values)


def position(*, opened_at: datetime, side: str = "long") -> PaperPosition:
    return PaperPosition(
        account_key=ACCOUNT,
        source_wallet=SOURCE,
        coin="BTC",
        side=side,
        size=Decimal("1"),
        entry_price=Decimal("100"),
        notional_usd=Decimal("100"),
        leverage=Decimal("10"),
        margin_usd=Decimal("10"),
        margin_mode="isolated",
        opened_at=opened_at,
    )


def source_fill(
    fill_id: str,
    *,
    at: datetime,
    direction: str = "Open Long",
    start_position: str = "0",
) -> dict[str, Any]:
    return {
        "externalFillId": fill_id,
        "coin": "BTC",
        "size": "1",
        "price": "100",
        "timestampMs": int(at.timestamp() * 1000),
        "rawJson": {"dir": direction, "startPosition": start_position},
    }


def stored_fill(fill: dict[str, Any]) -> WalletFill:
    """The source fill as the realtime feed stored it, two seconds after the trade."""

    filled_at = datetime.fromtimestamp(fill["timestampMs"] / 1000, tz=UTC)
    return WalletFill(
        wallet_address=SOURCE,
        external_fill_id=fill["externalFillId"],
        coin=fill["coin"],
        side="buy",
        price=Decimal(fill["price"]),
        size=Decimal(fill["size"]),
        timestamp_ms=fill["timestampMs"],
        received_at=filled_at + timedelta(seconds=2),
        raw_json=fill["rawJson"],
    )


def parts(fill: dict[str, Any]) -> list[SourceFillPart]:
    planned = plan_source_fill(fill)
    assert planned
    return planned


async def seed(session: AsyncSession, *items: object, **account_overrides: object) -> None:
    session.add_all(
        [
            WatchedWallet(address=SOURCE, enabled=True, copy_eligibility_started_at=BEFORE),
            account(**account_overrides),
        ]
    )
    await session.flush()
    session.add_all(list(items))
    await session.commit()


async def scope_of(
    session: AsyncSession,
    fill: dict[str, Any],
    *,
    source_selected_at: datetime | None = None,
    observed: bool = True,
) -> PaperFillScope:
    paper_account = await session.get(PaperTradingAccount, ACCOUNT)
    assert paper_account is not None
    filled_at = datetime.fromtimestamp(fill["timestampMs"] / 1000, tz=UTC)
    return await paper_fill_copy_scope(
        session,
        account=paper_account,
        source_wallet=SOURCE,
        fill=fill,
        first_observed_at=filled_at + timedelta(seconds=2) if observed else None,
        source_selected_at=source_selected_at,
    )


@pytest.mark.asyncio
async def test_a_fill_from_before_the_account_started_is_none_of_its_business(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    earlier_open = source_fill("earlier-open", at=BEFORE)
    earlier_close = source_fill(
        "earlier-close", at=BEFORE, direction="Close Long", start_position="1"
    )
    later_open = source_fill("later-open", at=AFTER)
    async with integration_sessionmaker() as session:
        await seed(session)
        before = await scope_of(session, earlier_open)
        before_close = await scope_of(session, earlier_close)
        after = await scope_of(session, later_open)
        # A fill without a stored first observation is judged by its time alone.
        unobserved_before = await scope_of(session, earlier_open, observed=False)
        unobserved_after = await scope_of(session, later_open, observed=False)

    assert [before.admits(part) for part in parts(earlier_open)] == [False]
    assert [before_close.admits(part) for part in parts(earlier_close)] == [False]
    assert [after.admits(part) for part in parts(later_open)] == [True]
    assert unobserved_before.follows_activation is False
    assert unobserved_after.follows_activation is True


@pytest.mark.asyncio
async def test_a_source_selected_later_starts_the_account_on_it_later(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    fill = source_fill("between", at=AFTER)
    async with integration_sessionmaker() as session:
        await seed(session)
        selected_before = await scope_of(session, fill, source_selected_at=BEFORE)
        selected_after = await scope_of(
            session, fill, source_selected_at=AFTER + timedelta(minutes=1)
        )

    assert selected_before.follows_activation is True
    assert selected_after.follows_activation is False


@pytest.mark.asyncio
async def test_a_copy_the_account_holds_is_followed_through_an_earlier_fill(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    held_since = BEFORE - timedelta(hours=1)
    close = source_fill("held-close", at=BEFORE, direction="Close Long", start_position="2")
    add = source_fill("held-add", at=BEFORE, direction="Open Long", start_position="2")
    flip = source_fill("held-flip", at=BEFORE, direction="Long > Short", start_position="1")
    flip["size"] = "3"
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=held_since))
        close_scope = await scope_of(session, close)
        add_scope = await scope_of(session, add)
        flip_scope = await scope_of(session, flip)

    assert close_scope.owned_side == "long"
    assert [close_scope.admits(part) for part in parts(close)] == [True]
    assert [add_scope.admits(part) for part in parts(add)] == [True]
    # The exit of the held side is followed; the new side would open a market.
    assert {part.action: flip_scope.admits(part) for part in parts(flip)} == {
        "flip_close": True,
        "flip_open": False,
    }


@pytest.mark.asyncio
async def test_a_copy_opened_after_the_fill_does_not_claim_it(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    # The source added to its position before the account started; the account
    # opened its own copy afterwards.
    add = source_fill("old-add", at=BEFORE, direction="Open Long", start_position="2")
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=AFTER))
        scope = await scope_of(session, add)

    assert scope.owned_side is None
    assert [scope.admits(part) for part in parts(add)] == [False]


def deep_books(*, sell: bool = False) -> dict[str, object]:
    return {
        coin: parse_order_book(
            {
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "levels": [
                    [{"px": "100" if sell else "99.99", "sz": "1000"}],
                    [{"px": "100.01" if sell else "100", "sz": "1000"}],
                ],
            }
        )
        for coin in ("BTC", "ETH")
    }


@pytest.fixture
def copy_market(monkeypatch: pytest.MonkeyPatch) -> None:
    allocation = CopySourceAllocation(
        source_wallet=SOURCE,
        source_label="Source",
        rank=1,
        pool_rank=1,
        score=Decimal("90"),
        allocation_pct=Decimal("0.2"),
        active=True,
        has_realtime_slot=True,
        status_reason="copy_candidate",
    )
    source_state = SourceAccountState(
        dex="",
        account_mode="default",
        collateral_token=0,
        size_decimals={"BTC": 5, "ETH": 4},
        perp_equity=Decimal("10000"),
        leverage_by_coin={"BTC": Decimal("10"), "ETH": Decimal("10")},
        positions_by_coin={
            "BTC": SourceCurrentPosition(coin="BTC", side="long", size=Decimal("1")),
            "ETH": SourceCurrentPosition(coin="ETH", side="long", size=Decimal("1")),
        },
        margin_mode_by_coin={"BTC": "isolated", "ETH": "isolated"},
    )

    async def allocations(*_: object, **__: object) -> dict[str, CopySourceAllocation]:
        return {SOURCE: allocation}

    async def source_states(**_: object) -> dict[str, SourceAccountState]:
        return {"": source_state}

    async def market_prices(**_: object) -> ExecutionMarketPrices:
        return ExecutionMarketPrices(
            prices={"BTC": Decimal("100"), "ETH": Decimal("100")},
            sources={"BTC": "test", "ETH": "test"},
        )

    async def order_books(*_: object, **__: object) -> dict[str, object]:
        return deep_books()

    async def risk_quotes(*_: object, **__: object) -> dict:
        from app.services.risk_quotes import parse_contexts

        now = datetime.now(UTC)
        return parse_contexts(
            [
                {"universe": [{"name": coin, "maxLeverage": 20} for coin in ("BTC", "ETH")]},
                [{"markPx": "100"}, {"markPx": "100"}],
            ],
            dex="",
            dex_index=0,
            received_at=now,
            requested_at=now,
        )

    monkeypatch.setattr(paper_trading_service.QuoteCache, "fetch", risk_quotes)
    monkeypatch.setattr(paper_trading_service, "copy_allocations", allocations)
    monkeypatch.setattr(paper_trading_service, "load_source_account_states", source_states)
    monkeypatch.setattr(paper_trading_service, "load_execution_market_prices", market_prices)
    monkeypatch.setattr(paper_trading_service, "load_paper_order_books", order_books)


class NoFees:
    async def terms_for(self, *_: object) -> dict[str, object]:
        return {}


@pytest.mark.asyncio
async def test_a_replay_opens_only_what_the_source_did_after_the_account_started(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    copy_market: None,
) -> None:
    earlier = source_fill("replayed-earlier", at=BEFORE)
    later = source_fill("replayed-later", at=AFTER)
    earlier["coin"] = "ETH"
    async with integration_sessionmaker() as session:
        # Both fills were stored on time back then, so the entry age rule lets a
        # replay of either through.
        await seed(session, stored_fill(earlier), stored_fill(later))
        result = await process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[earlier, later],
            settings=settings(),
            client=object(),  # type: ignore[arg-type]
            fee_schedule=NoFees(),  # type: ignore[arg-type]
        )
        await session.commit()
        positions = list((await session.scalars(select(PaperPosition))).all())
        records = list((await session.scalars(select(PaperCopyFill))).all())

    assert result.processed_fills == 1
    assert result.skipped_fills == 1
    assert [(row.coin, row.opened_at) for row in positions] == [("BTC", AFTER)]
    # The earlier fill leaves no record on the account, not even a skip.
    assert [row.source_fill_id for row in records] == ["replayed-later"]


@pytest.mark.asyncio
async def test_locked_account_preserves_another_sources_committed_fee(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    other_source = "0x" + "8" * 40
    async with integration_sessionmaker() as first:
        await seed(first)
        before = await first.get(PaperTradingAccount, ACCOUNT)
        assert before is not None and before.cash_balance_usd == 1000
        async with integration_sessionmaker() as other:
            await lock_paper_source_mutation(other, source_wallet=other_source)
            rows = await lock_paper_accounts_for_source_copy(other, source_wallet=other_source)
            apply_account_fee(rows[0], Decimal("4"))
            await other.commit()

        await lock_paper_source_mutation(first, source_wallet=SOURCE)
        locked = await lock_paper_accounts_for_source_copy(first, source_wallet=SOURCE)
        assert locked[0].cash_balance_usd == 996
        apply_account_fee(locked[0], Decimal("2"))
        await first.commit()

    async with integration_sessionmaker() as reader:
        saved = await reader.get(PaperTradingAccount, ACCOUNT)
        assert saved is not None
        assert saved.cash_balance_usd == saved.equity_usd == 994
        assert saved.fee_usd == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["funding", "pause", "reset", "duplicate", "deselection", "exit", "drift", "drift_exit"],
)
async def test_batch_checks_committed_changes_after_pricing(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    copy_market: None,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    config = settings(paper_copy_fee_rate=Decimal("0.01"))
    fill = source_fill("concurrent", at=AFTER)
    inventory = []
    if change in {"exit", "drift_exit"}:
        inventory.append(position(opened_at=STARTED_AT))
        fill = source_fill("exit", at=AFTER, direction="Close Long", start_position="1")
    else:
        fill["size"] = "50"
    pricing = asyncio.Event()
    resume = asyncio.Event()

    async def copy(session: AsyncSession) -> None:
        await process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[fill],
            settings=config,
            client=object(),  # type: ignore[arg-type]
            fee_schedule=NoFees(),  # type: ignore[arg-type]
        )

    async with integration_sessionmaker() as first:
        await seed(first, stored_fill(fill), *inventory)
        # Keep a reference as callers with expire_on_commit=False can do.
        original = await first.get(PaperTradingAccount, ACCOUNT)
        assert original is not None
        in_transaction = []

        async def wait_for_writer(*_: object, **__: object) -> dict[str, object]:
            if not pricing.is_set():
                in_transaction.append(first.in_transaction())
                pricing.set()
                await resume.wait()
            return deep_books(sell=change in {"exit", "drift_exit"})

        monkeypatch.setattr(paper_trading_service, "load_paper_order_books", wait_for_writer)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(copy(first))
            await pricing.wait()
            async with integration_sessionmaker() as writer:
                row = await writer.get(PaperTradingAccount, ACCOUNT, with_for_update=True)
                assert row is not None
                if change in {"drift", "drift_exit"}:
                    row.cash_balance_usd -= Decimal("2")
                elif change == "funding":
                    writer.add(
                        PaperFundingPayment(
                            position_id=uuid4(),
                            account_key=ACCOUNT,
                            source_wallet=SOURCE,
                            coin="ETH",
                            side="long",
                            funding_time=AFTER,
                            funding_rate=Decimal("0.001"),
                            size=200,
                            price=100,
                            amount_usd=-20,
                        )
                    )
                    apply_account_funding(row, Decimal("-20"))
                elif change == "pause":
                    row.exit_only_at = AFTER
                    row.exit_only_reason = "max_weekly_loss"
                elif change == "reset":
                    row.enabled = False
                    await reset_paper_trading_account_balance(
                        writer, account_key=ACCOUNT, settings=config
                    )
                    await set_paper_trading_account_enabled(
                        writer,
                        account_key=ACCOUNT,
                        enabled=True,
                        settings=config,
                        now=AFTER + timedelta(minutes=1),
                    )
                elif change in {"deselection", "exit"}:
                    await writer.execute(
                        update(WatchedWallet)
                        .where(WatchedWallet.address == SOURCE)
                        .values(copy_eligibility_started_at=None)
                    )
                else:
                    await copy(writer)
                await writer.commit()
            resume.set()

    async with integration_sessionmaker() as reader:
        saved = await reader.get(PaperTradingAccount, ACCOUNT)
        assert saved is not None
        records = list((await reader.scalars(select(PaperCopyFill))).all())
        positions = list((await reader.scalars(select(PaperPosition))).all())
        if change in {"funding", "duplicate"}:
            assert len(records) == len(positions) == 1
            assert records[0].action == "open"
            base = Decimal("980" if change == "funding" else "1000")
            assert records[0].notional_usd == base / 10
            assert saved.fee_usd == base / 1000
            assert saved.cash_balance_usd == base - saved.fee_usd
        elif change in {"exit", "drift_exit"}:
            assert not positions
            assert [record.action for record in records] == ["close"]
            assert saved.fee_usd == 1
            assert saved.cash_balance_usd == (997 if change == "drift_exit" else 999)
        elif change == "drift":
            assert not positions and saved.ledger_blocked_at is not None
            assert [record.skipped_reason for record in records] == ["paper_cash_mismatch"]
        else:
            assert not positions
            assert saved.cash_balance_usd == 1000
            if change == "reset":
                assert not records
            else:
                assert [record.action for record in records] == ["skip"]
                assert (
                    records[0].skipped_reason
                    == {
                        "pause": "paper_account_exit_only",
                        "deselection": "retained_source_new_position_blocked",
                    }[change]
                )
        assert in_transaction == [False]


@pytest.mark.asyncio
async def test_starting_a_paper_account_moves_its_copy_start(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    restart = STARTED_AT + timedelta(days=2)

    async def switch(enabled: bool, now: datetime) -> datetime:
        async with integration_sessionmaker() as session:
            updated = await set_paper_trading_account_enabled(
                session,
                account_key=ACCOUNT,
                enabled=enabled,
                settings=config,
                now=now,
            )
            await session.commit()
            return updated.copy_started_at

    async with integration_sessionmaker() as session:
        await seed(session)

    # Starting a running account again is no new start, and neither is a stop.
    assert await switch(True, STARTED_AT + timedelta(days=1)) == STARTED_AT
    assert await switch(False, STARTED_AT + timedelta(days=1)) == STARTED_AT
    assert await switch(True, restart) == restart

    async with integration_sessionmaker() as session:
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        # A tripped loss limit leaves the account exit only until it is started again.
        paper_account.exit_only_at = restart + timedelta(hours=1)
        paper_account.exit_only_reason = "daily_loss_limit"
        await session.commit()
    lifted = restart + timedelta(hours=2)
    assert await switch(True, lifted) == lifted


@pytest.mark.asyncio
async def test_a_new_account_and_a_configured_start_get_a_copy_start(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    def configured(*, enabled: bool) -> Settings:
        return settings(
            paper_copy_accounts=[
                PaperTradingAccountConfig(
                    key="paper_configured",
                    label="Configured",
                    starting_balance_usd=Decimal("1000"),
                    enabled=enabled,
                )
            ]
        )

    async def copy_start(config: Settings) -> datetime:
        async with integration_sessionmaker() as session:
            await sync_paper_trading_accounts(session, settings=config)
            await session.commit()
            created = await session.get(PaperTradingAccount, "paper_configured")
            assert created is not None
            return created.copy_started_at

    created_at = await copy_start(configured(enabled=False))
    unchanged = await copy_start(configured(enabled=False))
    started_at = await copy_start(configured(enabled=True))

    assert created_at is not None
    assert unchanged == created_at
    assert started_at > created_at


@pytest.fixture
def replay_market(copy_market: None, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    observations: list[str] = []

    async def watch(*_: object, source_wallet: str, **__: object) -> CopyBatchResult:
        observations.append(source_wallet)
        return CopyBatchResult()

    monkeypatch.setattr(paper_trading_service, "reconcile_open_paper_positions_for_source", watch)
    monkeypatch.setattr(paper_trading_service, "MARKET_FEE_SCHEDULE", NoFees())
    return observations


async def replay(session: AsyncSession, limit: int = 1000) -> CopyBatchResult:
    return await process_paper_copy_recovery(
        session,
        source_wallet=SOURCE,
        settings=settings(),
        client=object(),
        fill_limit_per_source=limit,
    )  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_replay_progresses_through_3001_ties_restarts_and_late_corrections(
    integration_sessionmaker: async_sessionmaker[AsyncSession], replay_market: list[str]
) -> None:
    async with integration_sessionmaker() as session:
        await seed(
            session,
            position(opened_at=BEFORE - timedelta(days=365)),
            *(stored_fill(source_fill(str(i), at=AFTER)) for i in range(3001, 0, -1)),
        )
    for offset in range(0, 3001, 1000):
        async with integration_sessionmaker() as session:
            await begin_turn(session, SOURCE)
            page = await stage_page(session, SOURCE, 1000)
            assert page is not None
            assert [int(f["externalFillId"]) for f in page.fills] == list(
                range(offset + 1, min(offset + 1001, 3002))
            )
            if offset == 0:
                session.add(stored_fill(source_fill("late", at=AFTER - timedelta(minutes=1))))
                await session.commit()
            # Simulate a crash after the durable handoff and again before commit.
            await paper_trading_service.acknowledge_page(session, page, 0)
            await session.rollback()
        async with integration_sessionmaker() as session:
            await replay(session)
            cursor = await session.get(PaperRecoveryCursor, SOURCE, populate_existing=True)
            assert cursor and cursor.pending is None
            assert await session.scalar(select(func.count()).select_from(PaperCopyFill)) == min(
                offset + 1000, 3001
            )
    async with integration_sessionmaker() as session:
        await replay(session)
        assert await session.scalar(select(func.count()).select_from(PaperCopyFill)) == 3002
        await session.execute(
            update(WalletFill).where(WalletFill.external_fill_id == "2").values(size=10)
        )
        await session.commit()
        await replay(session)
        cursor = await session.get(PaperRecoveryCursor, SOURCE, populate_existing=True)
        assert cursor and cursor.discovered == 3003 and cursor.duplicates == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(PaperCopyFill)
                .where(PaperCopyFill.skipped_reason == "recovery_entry_expired")
            )
            == 3002
        )
        assert await stage_page(session, SOURCE, 1000) is None
    assert replay_market == [SOURCE] * 6


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_during_retry", [False, True])
async def test_replay_scopes_flip_parts_and_retries_only_the_original_exit_after_retention(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    replace_during_retry: bool,
    replay_market: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flip = source_fill("flip", at=AFTER, direction="Long > Short", start_position="1")
    flip["size"] = "2"
    async with integration_sessionmaker() as session:
        await seed(
            session,
            position(opened_at=STARTED_AT),
            stored_fill(flip),
            account(key="late_start", copy_started_at=AFTER + timedelta(days=1)),
        )
        with monkeypatch.context() as patch:

            async def missing(**_: object) -> ExecutionMarketPrices:
                return ExecutionMarketPrices(prices={}, sources={})

            patch.setattr(paper_trading_service, "load_execution_market_prices", missing)
            await replay(session)
        exits, targets = await pending_exits(session, SOURCE, 10)
        assert len(exits) == len(targets) == 1
        health = await recovery_health(session)
        assert health.pending_exits == 1 and health.oldest_exit_at is not None
        rows = list(
            await session.scalars(select(PaperCopyFill).order_by(PaperCopyFill.sequence_index))
        )
        assert [row.account_key for row in rows] == [ACCOUNT, ACCOUNT]
        assert [row.skipped_reason for row in rows] == [
            "execution_price_unavailable",
            "recovery_entry_expired",
        ]
        await session.execute(delete(WalletFill))
        await session.commit()
    async with integration_sessionmaker() as session:
        if replace_during_retry:

            async def replace_position(*_: object, **__: object) -> dict:
                async with integration_sessionmaker() as writer:
                    await writer.execute(delete(PaperPosition))
                    writer.add(position(opened_at=AFTER + timedelta(minutes=1)))
                    await writer.commit()
                return {}

            monkeypatch.setattr(paper_trading_service, "load_paper_order_books", replace_position)
        await replay(session)
        assert await pending_exits(session, SOURCE, 10) == ([], {})
        if replace_during_retry:
            assert await session.scalar(select(PaperPosition.size)) == 1
            assert list(await session.scalars(select(PaperCopyFill.action))) == ["skip", "skip"]
            return
        assert await session.scalar(select(PaperPosition)) is None
        rows = list(
            await session.scalars(select(PaperCopyFill).order_by(PaperCopyFill.sequence_index))
        )
        assert [row.action for row in rows] == ["flip_close", "skip"]
        assert all(row.activation_at == STARTED_AT and row.balance_epoch == 1 for row in rows)


@pytest.mark.asyncio
async def test_recovery_rotates_even_when_pages_fail_and_still_checks_flatness(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    replay_market: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = [SOURCE, "0x" + "8" * 40, "0x" + "9" * 40]
    async with integration_sessionmaker() as session:
        held = [position(opened_at=BEFORE) for _ in sources]
        for row, source in zip(held, sources, strict=True):
            row.source_wallet = source
        await seed(session, *held, stored_fill(source_fill("crash", at=AFTER)))

        async def fail(*_: object, **__: object) -> None:
            raise RuntimeError("interrupted pricing")

        with monkeypatch.context() as patch:
            patch.setattr(paper_trading_service, "load_paper_order_books", fail)
            with pytest.raises(RuntimeError, match="interrupted pricing"):
                await replay(session)
        health = await recovery_health(session)
        assert health.stalled_passes == 1 and health.oldest_pending_at is not None
        assert health.replay_age_seconds is not None
        for expected in sources[1:]:
            assert await recovery_sources(session, max_sources=1) == [expected]
            await begin_turn(session, expected)
        assert await recovery_sources(session, max_sources=1) == [SOURCE]
        assert replay_market == [SOURCE]
        await replay(session)
        assert await session.scalar(select(func.count()).select_from(PaperCopyFill)) == 1


@pytest.mark.asyncio
async def test_changes_during_pricing_are_deferred_and_exits_cannot_hit_replacements(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    replay_market: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = position(opened_at=STARTED_AT)
    close = source_fill("corrected", at=AFTER, direction="Close Long", start_position="1")
    async with integration_sessionmaker() as session:
        await seed(session, original, stored_fill(close))

        async def change(*_: object, **__: object) -> dict:
            async with integration_sessionmaker() as writer:
                await writer.execute(update(WalletFill).values(size=Decimal("0.5")))
                await writer.execute(delete(PaperPosition))
                writer.add(position(opened_at=AFTER + timedelta(seconds=30)))
                await writer.commit()
            return {}

        with monkeypatch.context() as patch:
            patch.setattr(paper_trading_service, "load_paper_order_books", change)
            await replay(session)
        assert await session.scalar(select(PaperCopyFill)) is None
        await replay(session)
        result = await session.scalar(select(PaperCopyFill))
        assert result and result.skipped_reason == "recovery_exit_predates_position"
        assert await session.scalar(select(PaperPosition.size)) == 1


@pytest.mark.asyncio
async def test_replay_ties_sort_by_close_size_then_numeric_id_across_pages(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    fills = [
        source_fill("1", at=AFTER),
        source_fill("10", at=AFTER, direction="Close Long", start_position="2"),
        source_fill("2", at=AFTER, direction="Close Long", start_position="2"),
        source_fill("last", at=AFTER, direction="Close Long", start_position="3"),
    ]
    async with integration_sessionmaker() as session:
        await seed(session, *(stored_fill(fill) for fill in fills))
        await begin_turn(session, SOURCE)
        for expected in ["last", "2", "10", "1"]:
            page = await stage_page(session, SOURCE, 1)
            assert page and page.fills[0]["externalFillId"] == expected
            await paper_trading_service.acknowledge_page(session, page, 0)
            await session.commit()
        assert await stage_page(session, SOURCE, 1) is None


@pytest.mark.asyncio
async def test_replay_observes_an_earlier_revision_committed_after_a_later_one(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, *(stored_fill(source_fill(i, at=AFTER)) for i in ("1", "2")))
        await begin_turn(session, SOURCE)
        initial = await stage_page(session, SOURCE, 10)
        assert initial
        await paper_trading_service.acknowledge_page(session, initial, 0)
        await session.commit()
        async with (
            asyncio.timeout(15),
            integration_sessionmaker() as first,
            integration_sessionmaker() as second,
        ):
            # Inserts already serialize on watched_wallets. Corrections can commit out of order.
            await first.execute(
                update(WalletFill).where(WalletFill.external_fill_id == "1").values(size=2)
            )
            blocker = await first.scalar(text("select pg_backend_pid()"))
            await second.execute(
                update(WalletFill).where(WalletFill.external_fill_id == "2").values(size=3)
            )
            await second.commit()
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                task = group.create_task(stage_page(session, SOURCE, 10))
                # Wait until PostgreSQL confirms the reader is waiting on the ingestion fence.
                while not await second.scalar(
                    text(
                        "select exists(select from pg_locks where locktype='advisory' "
                        "and not granted and :blocker=any(pg_blocking_pids(pid)))"
                    ),
                    {"blocker": blocker},
                ):
                    await asyncio.sleep(0.01)
                await first.commit()
            page = task.result()
            assert page and [item["externalFillId"] for item in page.fills] == ["1", "2"]


async def test_attribution_preserves_rejection_and_records_the_next_book(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    copy_market: None,
) -> None:
    from sqlalchemy import delete

    from app.cli.paper_attribution import export
    from app.services.copy_policy import record_copy_policy
    from app.services.paper_attribution import attribution
    from app.services.paper_risk_service import record_paper_equity_snapshots

    config = settings(trading_copy_max_decision_age_seconds=1, decision_history_enabled=True)
    old = source_fill("delayed", at=datetime.now(UTC) - timedelta(seconds=30))
    async with integration_sessionmaker() as session:
        await seed(session, stored_fill(old))
        await record_copy_policy(session, settings=config)
        await session.commit()
        await process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[old],
            settings=config,
            client=object(),
            fee_schedule=NoFees(),
        )
        fill = await session.scalar(select(PaperCopyFill))
        assert fill and fill.skipped_reason == "decision_deadline_exceeded"
        trace = fill.raw_payload["trace"]
        assert trace["firstReceivedAt"] and trace["pricedAt"] and trace["pricingMs"] >= 0
        assert trace["simulatedAt"] is None
        await session.execute(delete(PaperCopyFill))
        await record_paper_equity_snapshots(
            session, mark_prices={}, now=datetime.now(UTC), settings=config
        )
        await session.commit()
        saved = await session.get(PaperTradingAccount, ACCOUNT)
        data = await export(session, saved)
        assert data["events"][0]["nextBook"]["asks"]
        assert data["execution"]["rejected"] == data["execution"]["openings"] == 1
        report = await attribution(session, saved, 300)
        assert report["execution"]["rejected"] == 1
        assert Decimal(report["policyResult"]["residual"]) == 0


async def test_decision_deadline_never_suppresses_a_close(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    copy_market: None,
) -> None:
    close = source_fill("exit", at=AFTER, direction="Close Long", start_position="1")
    async with integration_sessionmaker() as session:
        await seed(session, stored_fill(close), position(opened_at=BEFORE))
        await process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[close],
            settings=settings(trading_copy_max_decision_age_seconds=1),
            client=object(),
            fee_schedule=NoFees(),
        )
        fill = await session.scalar(select(PaperCopyFill))
        assert fill and fill.action == "close"
        assert fill.raw_payload["trace"]["simulatedAt"]
