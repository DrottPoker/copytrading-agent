"""Cash is reproducible and paper identities stay retired."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    AuditLog,
    PaperCashEpoch,
    PaperCashEvent,
    PaperCopyFill,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
    TradingAccount,
)
from app.services.paper_ledger import book_paper_cash_change, reconcile_paper_cash
from app.services.paper_risk_service import apply_account_funding
from app.services.paper_trading_service import (
    PaperAccountDeleteError,
    PaperAccountResetUnavailableError,
    create_paper_trading_account,
    delete_paper_trading_account,
    reset_paper_trading_account_balance,
    sync_paper_trading_accounts,
)

pytestmark = pytest.mark.integration
CONFIG = Settings(_env_file=None)
NOW = datetime.now(UTC)


async def create(session: AsyncSession) -> PaperTradingAccount:
    return await create_paper_trading_account(
        session, account_type="paper", starting_balance_usd=Decimal("1000"), settings=CONFIG
    )


@pytest.mark.asyncio
async def test_epoch_cash_is_exact_atomic_and_immutable(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        account = await create(session)
        key = account.key
        owner = account.account_id
        await session.commit()
        session.add(
            PaperCopyFill(
                account_key=key,
                source_wallet="s",
                source_fill_id="1",
                coin="ETH",
                action="close",
                realized_pnl_usd=Decimal("-5.0123"),
                fee_usd=Decimal("0.0012"),
                filled_at=NOW,
            )
        )
        account.cash_balance_usd -= Decimal("5.0135")
        session.add(
            PaperFundingPayment(
                position_id=uuid4(),
                account_key=key,
                source_wallet="s",
                coin="ETH",
                side="short",
                funding_time=NOW,
                funding_rate=Decimal("0.0001"),
                size=2,
                price=100,
                amount_usd=Decimal("0.02"),
            )
        )
        apply_account_funding(account, Decimal("0.02"))

        async def change(amount: str) -> bool:
            return await book_paper_cash_change(
                session,
                account_key=key,
                epoch=1,
                reference="receipt-1",
                kind="external",
                amount=Decimal(amount),
                reason="Test deposit",
                actor="test",
            )

        assert await change("25")
        assert not await change("25")
        with pytest.raises(ValueError, match="Conflicting"):
            await change("26")
        await session.commit()
        assert await session.scalar(select(func.sum(PaperCashEvent.amount_usd))) == Decimal(
            "1020.0065"
        )
        assert await session.scalar(select(PaperCashEpoch.cash_usd)) == account.cash_balance_usd
        await book_paper_cash_change(
            session,
            account_key=key,
            epoch=1,
            reference="test-rollback",
            kind="adjustment",
            amount=Decimal("-10"),
            reason="Check rollback",
            actor="test",
        )
        await session.rollback()
        assert await session.scalar(select(PaperCashEpoch.cash_usd)) == Decimal("1020.0065")
        with pytest.raises(DBAPIError, match="immutable"):
            await session.execute(update(PaperCashEvent).values(amount_usd=0))
        await session.rollback()
        reset = await reset_paper_trading_account_balance(session, account_key=key, settings=CONFIG)
        await session.commit()
        assert reset.account_id == owner and reset.balance_epoch == 2
        assert list(
            await session.scalars(select(PaperCashEpoch.cash_usd).order_by(PaperCashEpoch.epoch))
        ) == [Decimal("1020.0065"), 1000]
        with pytest.raises(ValueError, match="superseded"):
            await change("25")
        await delete_paper_trading_account(session, account_key=key, settings=CONFIG)
        await session.commit()
        replacement = await create(session)
        assert replacement.key != key and replacement.account_id != owner
        assert [x.key for x in await sync_paper_trading_accounts(session, settings=CONFIG)] == [
            replacement.key
        ]
        mirror = await session.get(TradingAccount, key)
        assert mirror and mirror.archived_at is not None
        assert await session.scalar(select(func.count()).select_from(PaperFundingPayment)) == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(PaperCashEvent)
                .where(PaperCashEvent.account_id == owner)
            )
            == 6
        )


@pytest.mark.asyncio
async def test_drift_is_local_latched_and_verified_independently(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        a, b = await create(session), await create(session)
        a.cash_balance_usd += Decimal("0.01")
        b.cash_balance_usd -= Decimal("0.010001")
        await reconcile_paper_cash(session, [a, b])
        assert a.ledger_blocked_at is None and b.ledger_blocked_at is not None
        await reconcile_paper_cash(session, [a, b])
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "paper_cash.mismatch")
            )
            == 1
        )
        b.cash_balance_usd = Decimal("1000")
        await reconcile_paper_cash(session, [b])
        assert b.ledger_blocked_at is not None
        await reconcile_paper_cash(session, [b], verify_events=True)
        assert b.ledger_blocked_at is None
        await session.execute(
            update(PaperCashEpoch)
            .where(PaperCashEpoch.account_id == a.account_id)
            .values(cash_usd=1000.01)
        )
        await reconcile_paper_cash(session, [a], verify_events=True)
        assert a.ledger_blocked_at is not None


@pytest.mark.asyncio
async def test_open_inventory_prevents_reset_and_archive(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        a = await create(session)
        session.add(
            PaperPosition(
                account_key=a.key,
                source_wallet="s",
                coin="ETH",
                side="long",
                size=1,
                entry_price=100,
                notional_usd=100,
                leverage=10,
                margin_usd=10,
                margin_mode="cross",
                opened_at=NOW,
            )
        )
        await session.commit()
        with pytest.raises(PaperAccountResetUnavailableError):
            await reset_paper_trading_account_balance(session, account_key=a.key, settings=CONFIG)
        with pytest.raises(PaperAccountDeleteError):
            await delete_paper_trading_account(session, account_key=a.key, settings=CONFIG)
        assert a.balance_epoch == 1 and a.archived_at is None
