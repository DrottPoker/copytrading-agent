from sqlalchemy import ColumnElement, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import DiscoveryWalletCandidate, WalletScore, WatchedWallet
from app.schemas.wallet import WalletCreate, WalletOverview, WalletUpdate, normalize_wallet_address
from app.services.realtime_subscription_state_service import (
    load_realtime_subscription_state,
    realtime_subscription_stale_after_seconds,
)
from app.services.wallet_cleanup_service import delete_wallet_related_rows
from app.services.wallet_labels import ensure_wallet_label_free


class WalletNotFoundError(Exception):
    pass


async def get_wallet_overview(session: AsyncSession, *, settings: Settings) -> WalletOverview:
    """Pool totals and subscriptions without account history or a database-wide report."""
    # Match the database report's fill estimate and all-wallet polling counters.
    result = await session.execute(
        text("""
        with counts as (
            select coalesce(sum(fill_count), 0) as synced,
                   count(*) filter (where fill_count > 0) as wallets_with_history
            from source_trade_sync_states
        )
        select now() as measured_at,
               count(*) filter (where w.archived_at is null) as pool,
               count(*) filter (where w.archived_at is not null) as archived,
               count(*) filter (where w.archived_at is null and w.enabled) as enabled,
               count(s.id) filter (where w.archived_at is null) as scored,
               count(*) filter (where w.archived_at is null and s.score >= 70) as strong,
               count(*) filter (where w.last_polled_at is null
                   or w.last_polled_at < now() - interval '24 hours') as stale_24h,
               count(*) filter (where w.last_polled_at is null) as unpolled,
               greatest((select synced from counts),
                        (select n_live_tup from pg_stat_user_tables
                         where schemaname = 'public' and relname = 'wallet_fills')
               ) as estimated_fills,
               (select wallets_with_history from counts) as wallets_with_history
        from watched_wallets w
        left join wallet_scores s on s.wallet_address = w.address
    """)
    )
    realtime = await load_realtime_subscription_state(
        session,
        stale_after_seconds=realtime_subscription_stale_after_seconds(
            settings.realtime_subscription_refresh_seconds
        ),
    )
    return WalletOverview(
        **result.mappings().one(),
        top_wallet_count=settings.trading_copy_top_wallet_count,
        desired_wallets=list(realtime.desired_wallets),
        monitored_wallets=sorted(realtime.monitored_wallets),
    )


async def list_wallets(
    session: AsyncSession,
    *,
    enabled: bool | None = None,
    archived: bool = False,
    query: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[WatchedWallet], int]:
    filters: list[ColumnElement[bool]] = [
        WatchedWallet.archived_at.is_not(None) if archived else WatchedWallet.archived_at.is_(None)
    ]
    if enabled is not None:
        filters.append(WatchedWallet.enabled.is_(enabled))
    if query:
        like_query = f"%{query.strip().lower()}%"
        filters.append(
            or_(
                func.lower(WatchedWallet.address).like(like_query),
                func.lower(WatchedWallet.label).like(like_query),
            )
        )

    ranked_scores = wallet_pool_rank_cte()
    base_query = (
        select(WatchedWallet, WalletScore, ranked_scores.c.pool_rank)
        .outerjoin(
            WalletScore,
            WalletScore.wallet_address == WatchedWallet.address,
        )
        .outerjoin(ranked_scores, ranked_scores.c.wallet_address == WatchedWallet.address)
    )
    count_query = select(func.count()).select_from(WatchedWallet)
    for condition in filters:
        base_query = base_query.where(condition)
        count_query = count_query.where(condition)

    result = await session.execute(
        base_query.order_by(
            WalletScore.score.desc().nulls_last(),
            WatchedWallet.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    total = await session.scalar(count_query)
    wallets: list[WatchedWallet] = []
    for wallet, score, pool_rank in result.all():
        wallet.score = score
        wallet.pool_rank = int(pool_rank) if pool_rank is not None else None
        wallets.append(wallet)
    return wallets, int(total or 0)


async def get_wallet(session: AsyncSession, address: str) -> WatchedWallet:
    normalized_address = normalize_wallet_address(address)
    ranked_scores = wallet_pool_rank_cte()
    result = await session.execute(
        select(WatchedWallet, WalletScore, ranked_scores.c.pool_rank)
        .outerjoin(WalletScore, WalletScore.wallet_address == WatchedWallet.address)
        .outerjoin(ranked_scores, ranked_scores.c.wallet_address == WatchedWallet.address)
        .where(WatchedWallet.address == normalized_address)
    )
    row = result.one_or_none()
    if row is None or row[0] is None:
        raise WalletNotFoundError(normalized_address)
    wallet = row[0]
    wallet.score = row[1]
    wallet.pool_rank = int(row[2]) if row[2] is not None else None
    return wallet


def wallet_pool_rank_cte():
    return (
        select(
            WalletScore.wallet_address,
            func.row_number()
            .over(
                order_by=(
                    WalletScore.score.desc(),
                    WalletScore.updated_at.desc(),
                    WalletScore.wallet_address.asc(),
                )
            )
            .label("pool_rank"),
        )
        .where(WalletScore.score.is_not(None))
        .cte("wallet_pool_rank")
    )


async def create_wallet(session: AsyncSession, payload: WalletCreate) -> WatchedWallet:
    await ensure_wallet_label_free(session, payload.label, address=payload.address)
    wallet = WatchedWallet(
        address=payload.address,
        label=payload.label,
        enabled=payload.enabled,
        notes=payload.notes,
    )
    session.add(wallet)
    await session.commit()
    await session.refresh(wallet)
    return wallet


async def update_wallet(
    session: AsyncSession,
    address: str,
    payload: WalletUpdate,
) -> WatchedWallet:
    wallet = await get_wallet(session, address)
    updates = payload.model_dump(exclude_unset=True)
    if "label" in updates:
        await ensure_wallet_label_free(session, updates["label"], address=wallet.address)
    for key, value in updates.items():
        setattr(wallet, key, value)
    if updates.get("enabled") is True:
        # Re-enabling an archived wallet returns it to the pool.
        if wallet.archived_at is not None:
            await restart_pool_stay(session, wallet.address)
        wallet.archived_at = None
        wallet.archive_reason = None

    await session.commit()
    await session.refresh(wallet)
    return wallet


async def restart_pool_stay(session: AsyncSession, address: str) -> None:
    """Count the stay in the pool from now, so archived time never counts toward it."""

    await session.execute(
        update(DiscoveryWalletCandidate)
        .where(
            DiscoveryWalletCandidate.wallet_address == address,
            DiscoveryWalletCandidate.status == "promoted",
        )
        .values(promoted_at=func.now())
    )


async def delete_wallet(session: AsyncSession, address: str) -> None:
    wallet = await get_wallet(session, address)
    await delete_wallet_related_rows(
        session,
        addresses=[wallet.address],
        strict_protection=True,
    )
    await session.commit()
