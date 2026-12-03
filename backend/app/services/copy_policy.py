"""The copy policy a paper decision was made under.

Paper results are only comparable while the policy behind them stays the same.
Every paper fill records the app version that wrote it and a fingerprint of the
copy policy: the copy engine version plus every setting that decides which
sources are followed, how a source fill is admitted and sized, and how paper
simulates execution and risk. The wallet ranking is not part of the policy:
scores move with every new source fill anyway.

A paper experiment account adds its experiment rules to the settings, so it
runs a policy of its own; an account on the live rules runs the shared policy.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import CopyPolicy, PaperTradingAccount
from app.services.paper_experiments import PaperExperimentRules, experiment_rules_from_payload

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


def copy_policy_settings(
    settings: Settings,
    experiment: PaperExperimentRules | None = None,
) -> dict[str, Any]:
    """The policy settings by name, as canonical JSON values, plus any experiment rules."""

    policy = {
        name: canonical_policy_value(getattr(settings, name, None))
        for name in COPY_POLICY_SETTING_NAMES
    }
    if experiment is not None:
        policy.update(experiment.policy_settings())
    return policy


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


def copy_policy_fingerprint(
    settings: Settings,
    experiment: PaperExperimentRules | None = None,
) -> str:
    return policy_fingerprint(COPY_ENGINE_VERSION, copy_policy_settings(settings, experiment))


def copy_policy_stamp(
    settings: Settings,
    experiment: PaperExperimentRules | None = None,
) -> CopyPolicyStamp:
    return CopyPolicyStamp(
        app_version=str(getattr(settings, "app_version", None) or "dev"),
        fingerprint=copy_policy_fingerprint(settings, experiment),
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
    """Register the running policies and move every paper account onto its own.

    An account on the live rules runs the shared policy, which this returns; an
    experiment account runs the shared policy plus its experiment rules. An
    account whose fingerprint changes starts its policy now; an account that
    only runs a new app version keeps its policy start. Only accounts that
    change are locked, in key order like every other paper account lock.
    """

    observed_at = now or datetime.now(UTC)
    stamp = copy_policy_stamp(settings)
    policies = {stamp.fingerprint: copy_policy_settings(settings)}
    wanted: dict[str, str] = {}
    rows = await session.execute(
        select(
            PaperTradingAccount.key,
            PaperTradingAccount.experiment_rules,
            PaperTradingAccount.policy_fingerprint,
            PaperTradingAccount.app_version,
        )
    )
    for row in rows:
        # Experiment rules never change after an account is created.
        experiment = experiment_rules_from_payload(row.experiment_rules)
        fingerprint = stamp.fingerprint
        if experiment is not None:
            policy_settings = copy_policy_settings(settings, experiment)
            fingerprint = policy_fingerprint(COPY_ENGINE_VERSION, policy_settings)
            policies.setdefault(fingerprint, policy_settings)
        if row.policy_fingerprint != fingerprint or row.app_version != stamp.app_version:
            wanted[row.key] = fingerprint

    for fingerprint, policy_settings in policies.items():
        await session.execute(
            insert(CopyPolicy)
            .values(
                fingerprint=fingerprint,
                engine_version=COPY_ENGINE_VERSION,
                settings=policy_settings,
                first_app_version=stamp.app_version,
                first_seen_at=observed_at,
            )
            .on_conflict_do_nothing(index_elements=["fingerprint"])
        )
    if not wanted:
        return stamp
    accounts = await session.scalars(
        select(PaperTradingAccount)
        .where(PaperTradingAccount.key.in_(sorted(wanted)))
        .order_by(PaperTradingAccount.key.asc())
        .with_for_update()
    )
    for account in accounts:
        fingerprint = wanted[account.key]
        if account.policy_fingerprint != fingerprint:
            account.policy_fingerprint = fingerprint
            account.policy_started_at = observed_at
        account.app_version = stamp.app_version
    return stamp
