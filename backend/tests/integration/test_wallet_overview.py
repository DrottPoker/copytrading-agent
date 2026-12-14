from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import SourceTradeSyncState, WalletScore, WatchedWallet
from app.services.database_stats_service import get_database_stats
from app.services.realtime_subscription_state_service import mark_realtime_subscription_state
from app.services.wallet_service import get_wallet_overview

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_overview_counts_the_whole_pool_but_excludes_archived_scores(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    active, disabled, archived = ["0x" + char * 40 for char in "abc"]
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                WatchedWallet(address=active, enabled=True, last_polled_at=now),
                WatchedWallet(address=disabled, enabled=False),
                WatchedWallet(address=archived, enabled=False, archived_at=now),
                WalletScore(wallet_address=active, score=Decimal("70")),
                WalletScore(wallet_address=archived, score=Decimal("90")),
                SourceTradeSyncState(wallet_address=active, fill_count=123),
            ]
        )
        await mark_realtime_subscription_state(
            session,
            status="connected",
            desired_wallets=[active],
            monitored_wallets=[active],
            worker_role="trading",
            worker_instance_id="test",
        )
        await session.commit()
        result = await get_wallet_overview(session, settings=Settings(_env_file=None))
        stats = await get_database_stats(session)

    assert (result.pool, result.enabled, result.archived) == (2, 1, 1)
    assert (result.scored, result.strong) == (1, 1)
    assert result.monitored_wallets == result.desired_wallets == [active]
    assert result.estimated_fills == stats.fills.total
    assert result.wallets_with_history == stats.fills.wallet_count == 1
    assert result.unpolled == stats.wallets.unpolled == 2
    assert result.stale_24h == stats.wallets.stale_24h == 2
