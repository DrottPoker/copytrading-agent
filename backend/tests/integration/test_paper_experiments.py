"""Paper experiment accounts, which change copy rules on purpose, on a real database."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import PaperCopyFill, PaperPosition, PaperTradingAccount, WatchedWallet
from app.services import paper_trading_service
from app.services.copy_policy import copy_policy_fingerprint
from app.services.copy_signal_service import SourceFillPart
from app.services.copy_types import CopyBatchResult
from app.services.paper_experiments import PaperExperimentRules
from app.services.paper_trading_service import (
    PaperAccountCreateError,
    apply_open_part,
    create_paper_trading_account,
    paper_account_reads,
    run_paper_retained_source_time_limits,
)

from .test_paper_simulation import (
    ACCOUNT,
    PRICES,
    SOURCE,
    MidsClient,
    account,
    allocation,
    position,
    settings,
    source_fill,
    source_state,
)

pytestmark = pytest.mark.integration

EXPERIMENT = "experiment_sim"
JOIN = PaperExperimentRules(join_preexisting_on_add=True)
HOLDS_AN_HOUR = PaperExperimentRules(min_source_hold_hours=Decimal("1"))
TWO_HOURS = PaperExperimentRules(retained_source_max_hold_hours=Decimal("2"))
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def add_part(*, held_before: str, size: str = "100") -> SourceFillPart:
    """A source add of ``size`` coins to a long it already held ``held_before`` coins of."""

    return SourceFillPart(
        action="open",
        side="long",
        source_size=Decimal(size),
        source_notional_usd=Decimal(size) * Decimal("100"),
        sequence_index=0,
        start_position=Decimal(held_before),
    )


async def seed(
    session: AsyncSession,
    *,
    rules: PaperExperimentRules,
    copied: bool,
    items: tuple[object, ...] = (),
) -> None:
    """An account on the live rules and an experiment account, both following SOURCE."""

    session.add_all(
        [
            WatchedWallet(
                address=SOURCE,
                enabled=True,
                copy_eligibility_started_at=NOW - timedelta(days=1) if copied else None,
            ),
            account(),
            account(
                key=EXPERIMENT,
                label="Experiment simulation",
                experiment_rules=rules.payload(),
            ),
        ]
    )
    await session.flush()
    session.add_all(list(items))
    await session.commit()


async def copy_add(
    session: AsyncSession,
    *,
    account_key: str,
    fill_id: str,
    held_before: str,
) -> CopyBatchResult:
    paper_account = await session.get(PaperTradingAccount, account_key)
    assert paper_account is not None
    return await apply_open_part(
        session,
        account=paper_account,
        allocation=allocation(),
        fill=source_fill(fill_id),
        part=add_part(held_before=held_before),
        source_perp_equity=Decimal("10000"),
        source_leverages={"BTC": Decimal("10")},
        market_prices=PRICES,
        mark_prices=PRICES.prices,
        settings=settings(),
        first_observed_at=datetime.now(UTC),
        source_account_state=source_state(holds=True),
    )


async def run_time_limits(
    sessionmaker: async_sessionmaker[AsyncSession],
    at: datetime,
    *,
    client: object | None = None,
) -> int:
    return await run_paper_retained_source_time_limits(
        sessionmaker,
        client=client or MidsClient(),  # type: ignore[arg-type]
        settings=settings(),
        now=at,
    )


@pytest.mark.asyncio
async def test_the_join_experiment_copies_a_preexisting_position_with_its_adds_alone(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:
        await seed(session, rules=JOIN, copied=True)
        live_rules = await copy_add(
            session, account_key=ACCOUNT, fill_id="first-add", held_before="300"
        )
        joined = await copy_add(
            session, account_key=EXPERIMENT, fill_id="first-add", held_before="300"
        )
        await session.commit()
        followed = await copy_add(
            session, account_key=EXPERIMENT, fill_id="second-add", held_before="400"
        )
        await session.commit()
        held = {row.account_key: row for row in await session.scalars(select(PaperPosition))}
        fills = {
            (row.account_key, row.source_fill_id): row
            for row in await session.scalars(select(PaperCopyFill))
        }

    # The live rules skip an add to a position the source held before it was copied.
    assert live_rules.skip_reasons == {"preexisting_source_position": 1}
    assert set(held) == {EXPERIMENT}
    assert (joined.processed_fills, followed.processed_fills) == (1, 1)
    # 200 USD allocation / 10,000 source equity: each 100 coin add copies 2
    # coins, and the 300 coins held before are never copied.
    assert held[EXPERIMENT].joined_preexisting
    assert held[EXPERIMENT].size == Decimal("4")
    first = fills[(EXPERIMENT, "first-add")]
    second = fills[(EXPERIMENT, "second-add")]
    assert (first.action, second.action) == ("open", "add")
    for record in (first, second):
        assert record.raw_payload is not None
        assert record.raw_payload["paper"]["experimentRule"] == "join_preexisting_on_add"
        assert record.policy_fingerprint == copy_policy_fingerprint(config, JOIN)
    assert fills[(ACCOUNT, "first-add")].policy_fingerprint == copy_policy_fingerprint(config)


@pytest.mark.asyncio
async def test_the_holding_time_experiment_skips_entries_of_quick_sources_only(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async def copy_open(account_key: str, fill_id: str, hold_hours: str | None) -> CopyBatchResult:
        paper_account = await session.get(PaperTradingAccount, account_key)
        assert paper_account is not None
        return await apply_open_part(
            session,
            account=paper_account,
            allocation=replace(
                allocation(),
                typical_hold_hours=Decimal(hold_hours) if hold_hours is not None else None,
            ),
            fill=source_fill(fill_id),
            part=add_part(held_before="0"),
            source_perp_equity=Decimal("10000"),
            source_leverages={"BTC": Decimal("10")},
            market_prices=PRICES,
            mark_prices=PRICES.prices,
            settings=settings(),
            first_observed_at=datetime.now(UTC),
            source_account_state=source_state(holds=True),
        )

    async with integration_sessionmaker() as session:
        await seed(session, rules=HOLDS_AN_HOUR, copied=True)
        live_rules = await copy_open(ACCOUNT, "quick", "0.25")
        quick = await copy_open(EXPERIMENT, "quick", "0.25")
        unknown = await copy_open(EXPERIMENT, "unknown", None)
        slow = await copy_open(EXPERIMENT, "slow", "1")
        await session.commit()
        skipped = await session.scalar(
            select(PaperCopyFill).where(
                PaperCopyFill.account_key == EXPERIMENT, PaperCopyFill.source_fill_id == "quick"
            )
        )
        accounts = list(await session.scalars(select(PaperTradingAccount)))
        rules = {
            read["key"]: read["experiment"]
            for read in paper_account_reads(accounts=accounts, positions=[])
        }

    assert live_rules.processed_fills == 1
    assert quick.skip_reasons == unknown.skip_reasons == {"source_hold_below_minimum": 1}
    assert slow.processed_fills == 1
    assert skipped is not None
    assert skipped.policy_fingerprint == copy_policy_fingerprint(settings(), HOLDS_AN_HOUR)
    assert rules[ACCOUNT] is None
    assert rules[EXPERIMENT]["min_source_hold_hours"] == Decimal("1")


@pytest.mark.asyncio
async def test_the_time_limit_closes_copies_of_a_reduce_only_source_after_the_limit(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    experiment_copy = position(account_key=EXPERIMENT, opened_at=NOW - timedelta(days=2))
    live_rules_copy = position(opened_at=NOW - timedelta(days=2))
    async with integration_sessionmaker() as session:
        await seed(
            session,
            rules=TWO_HOURS,
            copied=False,
            items=(experiment_copy, live_rules_copy),
        )

    assert await run_time_limits(integration_sessionmaker, NOW) == 0
    async with integration_sessionmaker() as session:
        marks = {
            row.account_key: row.source_retained_at
            for row in await session.scalars(select(PaperPosition))
        }
    # The first pass that sees the source reduce only starts the clock, for experiments only.
    assert marks == {EXPERIMENT: NOW, ACCOUNT: None}

    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(minutes=119)) == 0
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=2)) == 1
    async with integration_sessionmaker() as session:
        remaining = [row.account_key for row in await session.scalars(select(PaperPosition))]
        close = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.account_key == EXPERIMENT)
        )
        experiment_account = await session.get(PaperTradingAccount, EXPERIMENT)

    # The account on the live rules keeps waiting for its source to close.
    assert remaining == [ACCOUNT]
    assert close is not None
    assert close.source_fill_id == f"time-limit:{experiment_copy.id}"
    assert close.action == "close"
    assert close.raw_payload is not None
    assert close.raw_payload["paper"]["experimentRule"] == "retained_source_max_hold_hours"
    assert close.raw_payload["execution"]["priceSource"] == "time_limit_live_mid"
    assert close.policy_fingerprint == copy_policy_fingerprint(settings(), TWO_HOURS)
    # Opened at 100 and closed at the 110 mid.
    assert experiment_account is not None
    assert experiment_account.realized_pnl_usd == Decimal("10")


@pytest.mark.asyncio
async def test_the_time_limit_starts_over_when_the_source_is_copied_again(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    held = position(account_key=EXPERIMENT, opened_at=NOW - timedelta(days=2))
    async with integration_sessionmaker() as session:
        await seed(session, rules=TWO_HOURS, copied=False, items=(held,))

    async def set_copied(copied: bool) -> None:
        async with integration_sessionmaker() as session:
            await session.execute(
                update(WatchedWallet)
                .where(WatchedWallet.address == SOURCE)
                .values(copy_eligibility_started_at=NOW if copied else None)
            )
            await session.commit()

    async def retained_at() -> datetime | None:
        async with integration_sessionmaker() as session:
            return await session.scalar(
                select(PaperPosition.source_retained_at).where(PaperPosition.id == held.id)
            )

    assert await run_time_limits(integration_sessionmaker, NOW) == 0
    await set_copied(True)
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=1)) == 0
    assert await retained_at() is None

    await set_copied(False)
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=3)) == 0
    # The clock restarts when the source turns reduce only again.
    assert await retained_at() == NOW + timedelta(hours=3)
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=4)) == 0
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=5)) == 1


@pytest.mark.asyncio
async def test_reactivation_during_pricing_cancels_the_due_exit(integration_sessionmaker):
    held = position(account_key=EXPERIMENT)
    async with integration_sessionmaker() as session:
        await seed(session, rules=TWO_HOURS, copied=False, items=(held,))
    assert await run_time_limits(integration_sessionmaker, NOW) == 0

    class ReturningSource(MidsClient):
        async def all_mids(self):
            async with integration_sessionmaker.begin() as session:
                await session.execute(
                    update(WatchedWallet).values(
                        copy_eligibility_started_at=NOW + timedelta(hours=2)
                    )
                )
            return await super().all_mids()

    assert (
        await run_time_limits(
            integration_sessionmaker, NOW + timedelta(hours=2), client=ReturningSource()
        )
        == 0
    )
    async with integration_sessionmaker() as session:
        assert (await session.get(PaperPosition, held.id)).source_retained_at is None
        assert not await session.scalar(select(PaperCopyFill))


@pytest.mark.asyncio
async def test_brief_reselection_between_timeout_passes_restarts_the_clock(
    integration_sessionmaker, monkeypatch
):
    held = position(account_key=EXPERIMENT)
    async with integration_sessionmaker() as session:
        await seed(session, rules=TWO_HOURS, copied=False, items=(held,))
    assert await run_time_limits(integration_sessionmaker, NOW) == 0

    sources = AsyncMock(side_effect=[[allocation()], []])
    monkeypatch.setattr(paper_trading_service, "load_copy_source_allocations", sources)
    for _ in range(2):
        async with integration_sessionmaker.begin() as session:
            await paper_trading_service.refresh_copy_allocations(session, settings=settings())
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=3)) == 0
    async with integration_sessionmaker() as session:
        assert (await session.get(PaperPosition, held.id)).source_retained_at == NOW + timedelta(
            hours=3
        )


class EthMidsClient:
    async def all_mids(self) -> dict[str, str]:
        return {"ETH": "100"}


@pytest.mark.asyncio
async def test_a_time_limit_close_without_a_price_is_retried_on_the_next_pass(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    held = position(account_key=EXPERIMENT, coin="ETH", opened_at=NOW - timedelta(days=2))
    async with integration_sessionmaker() as session:
        await seed(session, rules=TWO_HOURS, copied=False, items=(held,))

    assert await run_time_limits(integration_sessionmaker, NOW) == 0
    # MidsClient has no ETH price, so the due close waits.
    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(hours=3)) == 0
    async with integration_sessionmaker() as session:
        waiting = await session.get(PaperPosition, held.id)
    assert waiting is not None
    assert waiting.source_retained_at == NOW

    closed = await run_time_limits(
        integration_sessionmaker,
        NOW + timedelta(hours=4),
        client=EthMidsClient(),
    )
    assert closed == 1


@pytest.mark.asyncio
async def test_without_an_experiment_time_limit_nothing_is_marked(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    held = position(account_key=EXPERIMENT, opened_at=NOW - timedelta(days=2))
    async with integration_sessionmaker() as session:
        await seed(session, rules=JOIN, copied=False, items=(held, position()))

    assert await run_time_limits(integration_sessionmaker, NOW + timedelta(days=30)) == 0
    async with integration_sessionmaker() as session:
        marks = [row.source_retained_at for row in await session.scalars(select(PaperPosition))]
    assert marks == [None, None]


@pytest.mark.asyncio
async def test_an_experiment_account_says_so_in_its_key_and_label_and_keeps_its_rules(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:

        async def create(experiment: PaperExperimentRules | None) -> PaperTradingAccount:
            return await create_paper_trading_account(
                session,
                account_type="paper",
                starting_balance_usd=Decimal("1000"),
                settings=config,
                experiment=experiment,
            )

        live_rules = await create(None)
        joining = await create(JOIN)
        limited = await create(TWO_HOURS)
        with pytest.raises(PaperAccountCreateError, match="must change at least one rule"):
            await create(PaperExperimentRules())
        await session.commit()
        stored = dict(
            (
                await session.execute(
                    text("select key, experiment_rules is null from paper_trading_accounts")
                )
            ).all()
        )
        reads = {
            read["key"]: read["experiment"]
            for read in paper_account_reads(accounts=[live_rules, joining], positions=[])
        }

    assert (live_rules.key, live_rules.label) == ("paper_1000", "Paper 1,000 USD")
    assert (joining.key, joining.label) == ("experiment_1000", "Experiment 1,000 USD")
    assert (limited.key, limited.label) == ("experiment_1000_2", "Experiment 1,000 USD #2")
    assert not (live_rules.enabled or joining.enabled or limited.enabled)
    assert joining.experiment_rules == {"join_preexisting_on_add": True}
    assert limited.experiment_rules == {"retained_source_max_hold_hours": "2"}
    # An account on the live rules stores SQL NULL, not a JSON null.
    assert stored == {"paper_1000": True, "experiment_1000": False, "experiment_1000_2": False}
    assert reads == {
        "paper_1000": None,
        "experiment_1000": {
            "join_preexisting_on_add": True,
            "retained_source_max_hold_hours": None,
            "min_source_hold_hours": None,
        },
    }
