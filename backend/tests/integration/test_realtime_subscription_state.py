from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.realtime_subscription_state_service import (
    load_realtime_subscription_state,
    mark_exit_watch_state,
    mark_realtime_subscription_state,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_realtime_subscription_state_round_trip(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    observed_at = datetime(2026, 7, 10, 12, tzinfo=UTC)
    async with integration_sessionmaker() as session:
        await mark_realtime_subscription_state(
            session,
            status="connecting",
            desired_wallets=("0xAAA", "0xBBB"),
            monitored_wallets=("0xAAA",),
            worker_role="trading",
            worker_instance_id="worker-1",
            observed_at=observed_at,
        )
        await session.commit()

    async with integration_sessionmaker() as session:
        snapshot = await load_realtime_subscription_state(
            session,
            stale_after_seconds=45,
            now=observed_at,
        )

    assert snapshot.status == "connecting"
    assert snapshot.desired_wallets == ("0xaaa", "0xbbb")
    assert snapshot.monitored_wallets == frozenset({"0xaaa"})


@pytest.mark.asyncio
async def test_exit_watched_sources_load_with_the_realtime_state_while_fresh(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    observed_at = datetime(2026, 7, 10, 12, tzinfo=UTC)
    async with integration_sessionmaker() as session:
        await mark_exit_watch_state(
            session,
            watched_wallets=("0xCCC",),
            worker_instance_id="worker-1",
            poll_interval_seconds=5,
            observed_at=observed_at,
        )
        await session.commit()

    async with integration_sessionmaker() as session:
        fresh = await load_realtime_subscription_state(
            session,
            stale_after_seconds=45,
            now=observed_at + timedelta(seconds=30),
        )
        stale = await load_realtime_subscription_state(
            session,
            stale_after_seconds=45,
            now=observed_at + timedelta(seconds=60),
        )

    assert fresh.exit_watched_wallets == frozenset({"0xccc"})
    assert stale.exit_watched_wallets == frozenset()
