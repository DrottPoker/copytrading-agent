from collections.abc import Sequence
from itertools import batched
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperTradingAccount, TradingAccount


async def list_trading_accounts(session: AsyncSession) -> list[TradingAccount]:
    result = await session.scalars(
        select(TradingAccount)
        .where(TradingAccount.archived_at.is_(None))
        .order_by(
            TradingAccount.account_type.asc(),
            TradingAccount.created_at.asc(),
            TradingAccount.key.asc(),
        )
    )
    return list(result.all())


async def sync_paper_trading_account_mirrors(
    session: AsyncSession,
    *,
    accounts: Sequence[PaperTradingAccount],
    network: str,
) -> None:
    # Filter before INSERT. A conflict with a false WHERE still takes a row lock.
    pending = []
    for account in sorted(accounts, key=lambda a: a.key):
        values: dict[str, Any] = {
            "key": account.key,
            "account_type": "paper",
            "label": account.label,
            "status": paper_account_status(account),
            "network": network,
            "wallet_address": None,
            "vault_address": None,
            "starting_balance_usd": account.starting_balance_usd,
            "cash_balance_usd": account.cash_balance_usd,
            "equity_usd": account.equity_usd,
            "realized_pnl_usd": account.realized_pnl_usd,
            "fee_usd": account.fee_usd,
            "config_payload": account.config_payload,
        }
        pending.append(values)

    for batch in batched(pending, 500, strict=False):
        fields = list(batch[0])
        rows = await session.execute(
            select(
                *(getattr(TradingAccount, name) for name in fields), TradingAccount.archived_at
            ).where(TradingAccount.key.in_([item["key"] for item in batch]))
        )
        existing = {row["key"]: row for row in rows.mappings()}
        missing = []
        changes = []
        for item in batch:
            current = existing.get(item["key"])
            if current is None:
                missing.append(item)
            elif (
                current["account_type"] == "paper"
                and current["archived_at"] is None
                and any(current[name] != item[name] for name in fields)
            ):
                changes.append(item)
        if missing:
            # Concurrent first refreshes can collide on either unique index.
            await session.execute(insert(TradingAccount).values(missing).on_conflict_do_nothing())
        if changes:
            stmt = insert(TradingAccount).values(changes)
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["key"],
                    where=(TradingAccount.account_type == "paper")
                    & TradingAccount.archived_at.is_(None),
                    set_={name: stmt.excluded[name] for name in fields if name != "key"},
                )
            )


def paper_account_status(account: PaperTradingAccount) -> str:
    return "enabled" if account.enabled else "exit_only"
