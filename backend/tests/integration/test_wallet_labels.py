"""Wallet labels stay unique in the pool, on a real database."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import DiscoveryWalletCandidate, WatchedWallet
from app.schemas.wallet import WalletCreate, WalletUpdate
from app.services.discovery_service import promote_discovery_candidates
from app.services.wallet_labels import WalletLabelTakenError
from app.services.wallet_service import create_wallet, update_wallet

pytestmark = pytest.mark.integration

POOL_WALLET = "0x" + "a" * 40
FIRST_CANDIDATE = "0x" + "b" * 36 + "1111"
SECOND_CANDIDATE = "0x" + "c" * 36 + "2222"
NAMED_CANDIDATE = "0x" + "d" * 40
LABEL = "Hyperdash profitable #51"


def accepted_candidate(address: str, *, label: str | None, rank: int) -> DiscoveryWalletCandidate:
    return DiscoveryWalletCandidate(
        wallet_address=address,
        source="test",
        source_label=label,
        source_rank=rank,
        status="accepted",
        backfill_status="succeeded",
    )


@pytest.mark.asyncio
async def test_promotion_gives_wallets_with_a_taken_label_their_address_tail(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add(WatchedWallet(address=POOL_WALLET, label=LABEL))
        session.add_all(
            [
                accepted_candidate(FIRST_CANDIDATE, label=LABEL, rank=1),
                accepted_candidate(SECOND_CANDIDATE, label=LABEL, rank=2),
                accepted_candidate(NAMED_CANDIDATE, label="Desk", rank=3),
            ]
        )
        await session.commit()

        result = await promote_discovery_candidates(
            session,
            source=None,
            limit=10,
            require_backfill=True,
            settings=Settings(_env_file=None),
        )
        rows = await session.execute(select(WatchedWallet.address, WatchedWallet.label))
        labels = {address: label for address, label in rows.all()}

    assert result.inserted == 3
    assert labels == {
        POOL_WALLET: LABEL,
        FIRST_CANDIDATE: f"{LABEL} (1111)",
        SECOND_CANDIDATE: f"{LABEL} (2222)",
        NAMED_CANDIDATE: "Desk",
    }
    assert {item.wallet_address: item.label for item in result.items} == {
        FIRST_CANDIDATE: f"{LABEL} (1111)",
        SECOND_CANDIDATE: f"{LABEL} (2222)",
        NAMED_CANDIDATE: "Desk",
    }


@pytest.mark.asyncio
async def test_two_candidates_sharing_a_free_label_do_not_collide(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                accepted_candidate(FIRST_CANDIDATE, label=LABEL, rank=1),
                accepted_candidate(SECOND_CANDIDATE, label=LABEL, rank=2),
            ]
        )
        await session.commit()

        result = await promote_discovery_candidates(
            session,
            source=None,
            limit=10,
            require_backfill=True,
            settings=Settings(_env_file=None),
        )
        rows = await session.execute(select(WatchedWallet.label))
        labels = sorted(str(label) for label in rows.scalars().all())

    assert result.inserted == 2
    assert LABEL in labels
    assert len(set(labels)) == 2


@pytest.mark.asyncio
async def test_a_hand_written_label_must_be_free(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await create_wallet(session, WalletCreate(address=POOL_WALLET, label=LABEL))
        await create_wallet(session, WalletCreate(address=NAMED_CANDIDATE, label="Desk"))

        with pytest.raises(WalletLabelTakenError):
            await create_wallet(session, WalletCreate(address=FIRST_CANDIDATE, label=LABEL))
        with pytest.raises(WalletLabelTakenError):
            await update_wallet(session, NAMED_CANDIDATE, WalletUpdate(label=LABEL))

        # A wallet keeps its own label, and wallets without a label never collide.
        kept = await update_wallet(session, POOL_WALLET, WalletUpdate(label=LABEL, notes="x"))
        await create_wallet(session, WalletCreate(address=FIRST_CANDIDATE))
        await create_wallet(session, WalletCreate(address=SECOND_CANDIDATE))

    assert kept.label == LABEL


@pytest.mark.asyncio
async def test_the_database_rejects_a_duplicate_label(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                WatchedWallet(address=POOL_WALLET, label=LABEL),
                WatchedWallet(address=NAMED_CANDIDATE, label=LABEL),
            ]
        )
        with pytest.raises(IntegrityError, match="ux_watched_wallets_label"):
            await session.commit()
