"""Unique display names for watched wallets.

Discovery names a wallet after its rank in the source at that moment, such as
"Hyperdash profitable #51". Ranks repeat between runs, so a second wallet with
a name that is taken gets the tail of its address appended.
"""

from collections.abc import Collection, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import WatchedWallet

MAX_WALLET_LABEL_LENGTH = 120
WALLET_LABEL_UNIQUE_INDEX = "ux_watched_wallets_label"
# Four hex characters tell wallets apart in practice; the full address always does.
ADDRESS_TAIL_LENGTHS = range(4, 41, 4)


class WalletLabelTakenError(Exception):
    def __init__(self, label: str) -> None:
        super().__init__(f"Another wallet is already named {label!r}.")
        self.label = label


def wallet_label_variants(label: str, address: str) -> list[str]:
    """The label itself, then the label with ever longer tails of the address."""

    hex_digits = address.lower().removeprefix("0x")
    variants = [label[:MAX_WALLET_LABEL_LENGTH]]
    for length in ADDRESS_TAIL_LENGTHS:
        suffix = f" ({hex_digits[-length:]})"
        variants.append(label[: MAX_WALLET_LABEL_LENGTH - len(suffix)].rstrip() + suffix)
    return variants


def unique_wallet_label(label: str, address: str, taken: Collection[str]) -> str:
    """The first variant of the label that no other wallet uses."""

    variants = wallet_label_variants(label, address)
    for variant in variants:
        if variant not in taken:
            return variant
    # Only a hand-written label can hold another wallet's full address; the
    # unique index then rejects the insert.
    return variants[-1]


async def unique_wallet_labels(
    session: AsyncSession,
    wanted: Mapping[str, str],
) -> dict[str, str]:
    """Resolve the wanted label per address against the stored and each other's labels."""

    if not wanted:
        return {}
    variants = {
        variant
        for address, label in wanted.items()
        for variant in wallet_label_variants(label, address)
    }
    result = await session.execute(
        select(WatchedWallet.label).where(
            WatchedWallet.label.in_(variants),
            WatchedWallet.address.not_in(list(wanted)),
        )
    )
    taken = {str(label) for label in result.scalars().all()}
    resolved: dict[str, str] = {}
    for address, label in wanted.items():
        resolved[address] = unique_wallet_label(label, address, taken)
        taken.add(resolved[address])
    return resolved


async def ensure_wallet_label_free(
    session: AsyncSession,
    label: str | None,
    *,
    address: str,
) -> None:
    """Reject a hand-written label that another wallet already has."""

    if label is None:
        return
    holder = await session.scalar(
        select(WatchedWallet.address)
        .where(WatchedWallet.label == label, WatchedWallet.address != address)
        .limit(1)
    )
    if holder is not None:
        raise WalletLabelTakenError(label)
