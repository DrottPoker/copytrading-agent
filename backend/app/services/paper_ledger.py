"""Shadow cash projection and account-local entry fence. Callers hold the account locks."""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, PaperCashEpoch, PaperCashEvent, PaperTradingAccount

logger = logging.getLogger(__name__)
MAX_DIFFERENCE = Decimal("0.01")


async def reconcile_paper_cash(
    session: AsyncSession, accounts: Sequence[PaperTradingAccount], *, verify_events: bool = False
) -> None:
    """Check the fast projection on the entry path and independently sum events on risk passes."""
    if not accounts:
        return
    ids = [row.account_id for row in accounts]
    projection = {
        (row.account_id, row.epoch): row.cash_usd
        for row in await session.execute(
            select(PaperCashEpoch.account_id, PaperCashEpoch.epoch, PaperCashEpoch.cash_usd).where(
                PaperCashEpoch.account_id.in_(ids)
            )
        )
    }
    totals = projection
    if verify_events:
        totals = {
            (row.account_id, row.epoch): row.total
            for row in await session.execute(
                select(
                    PaperCashEvent.account_id,
                    PaperCashEvent.epoch,
                    func.sum(PaperCashEvent.amount_usd).label("total"),
                )
                .join(
                    PaperTradingAccount, PaperTradingAccount.account_id == PaperCashEvent.account_id
                )
                .where(
                    PaperCashEvent.account_id.in_(ids),
                    PaperCashEvent.epoch == PaperTradingAccount.balance_epoch,
                )
                .group_by(PaperCashEvent.account_id, PaperCashEvent.epoch)
            )
        }
    for account in accounts:
        key = (account.account_id, account.balance_epoch)
        expected = totals.get(key)
        ok = (
            expected is not None
            and projection.get(key) == expected
            and abs(account.cash_balance_usd - expected) <= MAX_DIFFERENCE
        )
        # A fast check must never clear a failed independent audit.
        if ok and (not verify_events or account.ledger_blocked_at is None):
            continue
        if not ok and account.ledger_blocked_at is not None:
            continue
        account.ledger_blocked_at = None if ok else datetime.now(UTC)
        action = "paper_cash.reconciled" if ok else "paper_cash.mismatch"
        session.add(
            AuditLog(
                actor="worker",
                action=action,
                payload={
                    "accountKey": account.key,
                    "epoch": account.balance_epoch,
                    "stored": str(account.cash_balance_usd),
                    "projected": str(projection.get(key)),
                    "expected": str(expected),
                },
            )
        )
        if not ok:
            logger.error(
                "Paper ledger mismatch, entries stopped for account=%s epoch=%s",
                account.key,
                account.balance_epoch,
            )


async def book_paper_cash_change(
    session: AsyncSession,
    *,
    account_key: str,
    epoch: int,
    kind: Literal["external", "adjustment"],
    reference: str,
    amount: Decimal,
    reason: str,
    actor: str,
) -> bool:
    """Book a documented movement once. Never infer an adjustment from a discrepancy."""
    if (
        kind not in {"external", "adjustment"}
        or not amount.is_finite()
        or not amount
        or not all(value.strip() for value in (reference, reason, actor))
    ):
        raise ValueError("A finite amount, reference, reason and actor are required.")
    account = await session.scalar(
        select(PaperTradingAccount)
        .where(PaperTradingAccount.key == account_key, PaperTradingAccount.archived_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if account is None or account.balance_epoch != epoch:
        raise ValueError("Unknown or superseded paper epoch.")
    event_key = "change:" + reference
    inserted = await session.scalar(
        insert(PaperCashEvent)
        .values(
            account_id=account.account_id,
            epoch=epoch,
            event_key=event_key,
            kind=kind,
            amount_usd=amount,
            reason=reason,
        )
        .on_conflict_do_nothing()
        .returning(PaperCashEvent.event_key)
    )
    if inserted is None:
        previous = await session.get(PaperCashEvent, (account.account_id, epoch, event_key, kind))
        if previous is None or (previous.amount_usd, previous.reason) != (amount, reason):
            raise ValueError("Conflicting cash event reference.")
        return False
    account.cash_balance_usd += amount
    account.equity_usd = account.cash_balance_usd
    session.add(
        AuditLog(
            actor=actor,
            action="paper_cash." + kind,
            payload={
                "accountKey": account_key,
                "epoch": epoch,
                "reference": reference,
                "amount": str(amount),
                "reason": reason,
            },
        )
    )
    return True
