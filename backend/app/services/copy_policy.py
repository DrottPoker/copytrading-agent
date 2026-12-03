"""The copy policy a paper decision was made under.

Paper results are only comparable while the policy behind them stays the same.
Every paper fill records the app version that wrote it and a fingerprint of the
copy policy: the copy engine version plus every setting that decides which
sources are followed, how a source fill is admitted and sized, and how paper
simulates execution and risk. The wallet ranking is not part of the policy:
scores move with every new source fill anyway.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import CopyPolicy, PaperTradingAccount

# Bump with every code change that alters a copy decision or the paper
# simulation, so results before and after the change get different fingerprints.
# The value is the date of the change, with .2, .3 for later changes that day.
COPY_ENGINE_VERSION = "2026-12-03.2"

POLICY_SETTING_PREFIXES = ("trading_copy_", "paper_copy_")
# Rules outside the prefixes: the realtime slot count and the loss limits paper
# shares with live.
EXTRA_POLICY_SETTINGS = (
    "max_realtime_wallets",
    "live_trading_max_source_loss_pct",
    "live_trading_max_daily_loss_pct",
    "live_trading_max_weekly_loss_pct",
    "live_trading_max_drawdown_pct",
    "live_trading_hard_stop_drawdown_pct",
)
# A switch and the account list, not rules.
NON_POLICY_SETTINGS = frozenset({"paper_copy_accounts", "paper_copy_enabled"})
COPY_POLICY_SETTING_NAMES: tuple[str, ...] = tuple(
    sorted(
        {
            name
            for name in Settings.model_fields
            if name.startswith(POLICY_SETTING_PREFIXES) and name not in NON_POLICY_SETTINGS
        }
        | set(EXTRA_POLICY_SETTINGS)
    )
)
FINGERPRINT_LENGTH = 12
ENGINE_VERSION_CHANGE = "engine_version"


@dataclass(frozen=True)
class CopyPolicyStamp:
    app_version: str
    fingerprint: str


def copy_policy_settings(settings: Settings) -> dict[str, Any]:
    """The policy settings by name, as canonical JSON values."""

    return {
        name: canonical_policy_value(getattr(settings, name, None))
        for name in COPY_POLICY_SETTING_NAMES
    }


def canonical_policy_value(value: Any) -> Any:
    # One spelling per value, so 2 and 2.0 in a config file fingerprint alike.
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, list | tuple):
        return [canonical_policy_value(item) for item in value]
    return value


def policy_fingerprint(engine_version: str, policy_settings: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {"engineVersion": engine_version, "settings": policy_settings},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


def copy_policy_fingerprint(settings: Settings) -> str:
    return policy_fingerprint(COPY_ENGINE_VERSION, copy_policy_settings(settings))


def copy_policy_stamp(settings: Settings) -> CopyPolicyStamp:
    return CopyPolicyStamp(
        app_version=str(getattr(settings, "app_version", None) or "dev"),
        fingerprint=copy_policy_fingerprint(settings),
    )


def copy_policy_changes(previous: CopyPolicy, current: CopyPolicy) -> list[str]:
    """What differs between two recorded policies: the engine version, then setting names."""

    changes = [ENGINE_VERSION_CHANGE] if previous.engine_version != current.engine_version else []
    names = sorted(set(previous.settings) | set(current.settings))
    changes.extend(
        name for name in names if previous.settings.get(name) != current.settings.get(name)
    )
    return changes


async def record_copy_policy(
    session: AsyncSession,
    *,
    settings: Settings,
    now: datetime | None = None,
) -> CopyPolicyStamp:
    """Register the running policy and move every paper account onto it.

    An account whose fingerprint changes starts its policy now; an account that
    only runs a new app version keeps its policy start. Accounts are locked in
    key order, like every other paper account lock.
    """

    observed_at = now or datetime.now(UTC)
    stamp = copy_policy_stamp(settings)
    await session.execute(
        insert(CopyPolicy)
        .values(
            fingerprint=stamp.fingerprint,
            engine_version=COPY_ENGINE_VERSION,
            settings=copy_policy_settings(settings),
            first_app_version=stamp.app_version,
            first_seen_at=observed_at,
        )
        .on_conflict_do_nothing(index_elements=["fingerprint"])
    )
    accounts = await session.scalars(
        select(PaperTradingAccount)
        .where(
            or_(
                PaperTradingAccount.policy_fingerprint.is_distinct_from(stamp.fingerprint),
                PaperTradingAccount.app_version.is_distinct_from(stamp.app_version),
            )
        )
        .order_by(PaperTradingAccount.key.asc())
        .with_for_update()
    )
    for account in accounts:
        if account.policy_fingerprint != stamp.fingerprint:
            account.policy_fingerprint = stamp.fingerprint
            account.policy_started_at = observed_at
        account.app_version = stamp.app_version
    return stamp
