"""Copy policy records and the paper results they separate, on a real database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import CopyPolicy, PaperCopyFill, PaperTradingAccount
from app.services.copy_policy import (
    COPY_ENGINE_VERSION,
    CopyPolicyStamp,
    copy_policy_changes,
    copy_policy_fingerprint,
    record_copy_policy,
)
from app.services.paper_experiments import PaperExperimentRules
from app.services.paper_performance_service import load_paper_policy_segments
from app.services.paper_trading_service import get_paper_account_performance

pytestmark = pytest.mark.integration

ACCOUNT = "paper_policy"
SOURCE = "0x" + "7" * 40
FIRST_RECORDED_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
RESET_AT = datetime(2026, 11, 1, tzinfo=UTC)


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def paper_account(**overrides: object) -> PaperTradingAccount:
    values: dict = {
        "key": ACCOUNT,
        "label": "Paper policy",
        "starting_balance_usd": Decimal("1000"),
        "cash_balance_usd": Decimal("1000"),
        "equity_usd": Decimal("1000"),
        "realized_pnl_usd": Decimal("0"),
        "fee_usd": Decimal("0"),
        "enabled": True,
    }
    values.update(overrides)
    return PaperTradingAccount(**values)


def paper_fill(
    fill_id: str,
    *,
    days_after_reset: int,
    fingerprint: str | None,
    app_version: str | None = None,
    action: str = "open",
    pnl: str = "0",
    fee: str = "0",
) -> PaperCopyFill:
    return PaperCopyFill(
        account_key=ACCOUNT,
        source_wallet=SOURCE,
        source_fill_id=fill_id,
        coin="BTC",
        action=action,
        side="long",
        realized_pnl_usd=Decimal(pnl),
        fee_usd=Decimal(fee),
        filled_at=RESET_AT + timedelta(days=days_after_reset),
        app_version=app_version,
        policy_fingerprint=fingerprint,
    )


async def record(
    sessionmaker: async_sessionmaker[AsyncSession],
    config: Settings,
    *,
    at: datetime,
) -> tuple[CopyPolicyStamp, PaperTradingAccount]:
    async with sessionmaker() as session:
        stamp = await record_copy_policy(session, settings=config, now=at)
        await session.commit()
        account = await session.get(PaperTradingAccount, ACCOUNT)
    assert account is not None
    return stamp, account


@pytest.mark.asyncio
async def test_recording_the_policy_moves_accounts_only_when_the_policy_changes(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add(paper_account())
        await session.commit()

    first, account = await record(
        integration_sessionmaker,
        settings(app_version="v1"),
        at=FIRST_RECORDED_AT,
    )
    assert account.policy_fingerprint == first.fingerprint
    assert account.policy_started_at == FIRST_RECORDED_AT
    assert account.app_version == "v1"

    # A new deploy of the same rules keeps the policy start.
    redeployed, account = await record(
        integration_sessionmaker,
        settings(app_version="v2"),
        at=FIRST_RECORDED_AT + timedelta(hours=1),
    )
    assert redeployed.fingerprint == first.fingerprint
    assert account.policy_started_at == FIRST_RECORDED_AT
    assert account.app_version == "v2"

    # A changed rule starts a new policy.
    changed, account = await record(
        integration_sessionmaker,
        settings(app_version="v2", trading_copy_max_entry_age_seconds=15),
        at=FIRST_RECORDED_AT + timedelta(hours=2),
    )
    assert changed.fingerprint != first.fingerprint
    assert account.policy_fingerprint == changed.fingerprint
    assert account.policy_started_at == FIRST_RECORDED_AT + timedelta(hours=2)

    async with integration_sessionmaker() as session:
        policies = {
            policy.fingerprint: policy for policy in await session.scalars(select(CopyPolicy))
        }
    assert set(policies) == {first.fingerprint, changed.fingerprint}
    # The registry keeps the deploy that first ran each policy.
    assert policies[first.fingerprint].first_app_version == "v1"
    assert policies[first.fingerprint].engine_version == COPY_ENGINE_VERSION
    assert copy_policy_changes(policies[first.fingerprint], policies[changed.fingerprint]) == [
        "trading_copy_max_entry_age_seconds"
    ]


@pytest.mark.asyncio
async def test_an_experiment_account_runs_a_policy_of_its_own(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    rules = PaperExperimentRules(join_preexisting_on_add=True)
    experiment_key = "experiment_policy"
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                paper_account(),
                paper_account(
                    key=experiment_key,
                    label="Experiment policy",
                    experiment_rules=rules.payload(),
                ),
            ]
        )
        await session.commit()

    async def experiment_account() -> PaperTradingAccount:
        async with integration_sessionmaker() as session:
            account = await session.get(PaperTradingAccount, experiment_key)
        assert account is not None
        return account

    first_config = settings(app_version="v1")
    first, account = await record(integration_sessionmaker, first_config, at=FIRST_RECORDED_AT)
    experiment = await experiment_account()

    # The account on the live rules runs the shared policy the recording returns.
    assert first.fingerprint == copy_policy_fingerprint(first_config)
    assert account.policy_fingerprint == first.fingerprint
    assert experiment.policy_fingerprint == copy_policy_fingerprint(first_config, rules)
    assert experiment.policy_started_at == FIRST_RECORDED_AT
    assert experiment.app_version == "v1"
    async with integration_sessionmaker() as session:
        policies = {
            policy.fingerprint: policy for policy in await session.scalars(select(CopyPolicy))
        }
    assert set(policies) == {first.fingerprint, experiment.policy_fingerprint}
    # Seen from the experiment, the shared policy lacks its rule.
    assert copy_policy_changes(
        policies[experiment.policy_fingerprint], policies[first.fingerprint]
    ) == ["experiment.join_preexisting_on_add"]
    assert copy_policy_changes(
        policies[first.fingerprint], policies[experiment.policy_fingerprint]
    ) == ["new_settings"]

    # A changed shared rule moves both accounts; the experiment keeps its rule.
    changed_config = settings(app_version="v2", trading_copy_max_entry_age_seconds=15)
    changed_at = FIRST_RECORDED_AT + timedelta(hours=1)
    changed, account = await record(integration_sessionmaker, changed_config, at=changed_at)
    experiment = await experiment_account()

    assert account.policy_fingerprint == changed.fingerprint
    assert experiment.policy_fingerprint == copy_policy_fingerprint(changed_config, rules)
    assert experiment.policy_started_at == changed_at
    assert experiment.app_version == "v2"


@pytest.mark.asyncio
async def test_performance_separates_the_fills_of_each_policy(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    older = settings(app_version="v1", trading_copy_max_entry_age_seconds=30)
    current = settings(app_version="v2")
    older_fingerprint = copy_policy_fingerprint(older)
    current_fingerprint = copy_policy_fingerprint(current)
    async with integration_sessionmaker() as session:
        session.add(paper_account(balance_reset_at=RESET_AT))
        await session.commit()
    await record(integration_sessionmaker, older, at=FIRST_RECORDED_AT - timedelta(days=30))
    await record(integration_sessionmaker, current, at=FIRST_RECORDED_AT)

    async with integration_sessionmaker() as session:
        session.add_all(
            [
                paper_fill("before-reset", days_after_reset=-1, fingerprint=None),
                paper_fill("untagged", days_after_reset=1, fingerprint=None, action="skip"),
                paper_fill(
                    "older-open",
                    days_after_reset=2,
                    fingerprint=older_fingerprint,
                    app_version="v1",
                ),
                paper_fill(
                    "older-skip",
                    days_after_reset=3,
                    fingerprint=older_fingerprint,
                    app_version="v1",
                    action="skip",
                ),
                paper_fill(
                    "current-close",
                    days_after_reset=4,
                    fingerprint=current_fingerprint,
                    app_version="v2",
                    action="close",
                    pnl="12",
                    fee="1",
                ),
            ]
        )
        await session.commit()
        segments = await load_paper_policy_segments(
            session,
            account_key=ACCOUNT,
            since=RESET_AT,
            current_fingerprint=current_fingerprint,
        )
        performance = await get_paper_account_performance(
            session,
            account_key=ACCOUNT,
            settings=current,
        )

    assert [
        (
            segment.policy_fingerprint,
            segment.fill_count,
            segment.copied_fill_count,
            segment.is_current,
        )
        for segment in segments
    ] == [
        (None, 1, 0, False),
        (older_fingerprint, 2, 1, False),
        (current_fingerprint, 1, 1, True),
    ]
    untagged, older_segment, current_segment = segments
    assert untagged.changed_settings is None
    assert untagged.engine_version is None
    assert older_segment.app_versions == ["v1"]
    assert older_segment.engine_version == COPY_ENGINE_VERSION
    assert older_segment.changed_settings == ["trading_copy_max_entry_age_seconds"]
    assert current_segment.changed_settings == []
    assert current_segment.realized_pnl_usd == Decimal("12")
    assert current_segment.fee_usd == Decimal("1")

    assert performance.policy_fingerprint == current_fingerprint
    assert performance.policy_started_at == FIRST_RECORDED_AT
    assert performance.policy_mixed is True
    assert [segment.policy_fingerprint for segment in performance.policy_segments] == [
        None,
        older_fingerprint,
        current_fingerprint,
    ]
