"""Paper quality ties fills and exposure to observed positions, never to wallet labels."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select

from app.api.routes_paper_trading import paper_quality
from app.db.models import (
    PaperAccountEquitySnapshot,
    PaperAttributionPoint,
    PaperCopyAllocation,
    PaperCopyFill,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
)
from app.services.paper_ledger import book_paper_cash_change
from app.services.paper_risk_service import record_paper_equity_snapshots
from app.services.paper_trading_service import process_paper_copy_fills

from .test_paper_copy_activation import (
    ACCOUNT,
    SOURCE,
    STARTED_AT,
    NoFees,
    account,
    copy_market,  # noqa: F401
    position,
    seed,
    settings,
    source_fill,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def allocation(key, active):
    return PaperCopyAllocation(
        account_key=key,
        source_wallet=SOURCE,
        rank=1,
        active=active,
        allocation_pct=D("0.2"),
        allocation_usd=200,
        max_total_allocation_pct=1,
    )


async def sample(session, at, mark):
    await record_paper_equity_snapshots(
        session,
        mark_prices={"BTC": D(mark)},
        now=at,
        settings=settings(
            decision_history_enabled=False,
            paper_copy_equity_snapshot_seconds=300,
        ),
    )
    await session.commit()


@pytest.mark.usefixtures("copy_market")
async def test_reopening_same_market_splits_old_and_new_positions(integration_sessionmaker):
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        held = position(opened_at=STARTED_AT)
        await seed(session, held, allocation(ACCOUNT, False))
        original_id = str(held.id)
        await sample(session, now - timedelta(minutes=6), 95)
        for fill in [
            source_fill("end", at=now, direction="Close Long", start_position="1"),
            source_fill("again", at=now),
        ]:
            await process_paper_copy_fills(
                session,
                source_wallet=SOURCE,
                fills=[fill],
                first_observed_at_by_fill_id={fill["externalFillId"]: now},
                settings=settings(paper_copy_fee_rate=D("0.001")),
                client=object(),
                fee_schedule=NoFees(),
            )
        await sample(session, now - timedelta(minutes=1), 110)
        new_position = await session.scalar(select(PaperPosition))
        assert new_position and str(new_position.id) != original_id
        fills = {f.action: f for f in await session.scalars(select(PaperCopyFill))}
        assert fills["close"].raw_payload["positionId"] == original_id
        assert fills["open"].raw_payload["positionId"] == str(new_position.id)
        old_pnl = fills["close"].realized_pnl_usd + 5 - fills["close"].fee_usd
        new_pnl = new_position.size * (110 - new_position.entry_price) - fills["open"].fee_usd

    async with integration_sessionmaker() as session:
        data = await paper_quality(session, 1, ACCOUNT)
        result = data["accounts"][0]["result"]
        assert not result["partial"] and result["residual"] == 0
        assert result["carried"] == old_pnl and result["new"] == new_pnl
        assert result["equityChange"] == old_pnl + new_pnl
        assert result["unassigned"] == 0
        response = str(jsonable_encoder(data))
        assert SOURCE not in response and original_id not in response
        assert str(new_position.id) not in response


async def test_legacy_sample_shows_gross_but_never_infers_membership(integration_sessionmaker):
    at = datetime.now(UTC) - timedelta(minutes=5)
    async with integration_sessionmaker() as session:
        await seed(session, allocation(ACCOUNT, True))
        session.add_all(
            [
                PaperAccountEquitySnapshot(account_key=ACCOUNT, recorded_at=at, equity_usd=1000),
                PaperAttributionPoint(
                    account_key=ACCOUNT,
                    balance_epoch=1,
                    observed_at=at,
                    boundary=False,
                    state={
                        "equity": "1000",
                        "gross": "120",
                        "inventory": [{"source": SOURCE, "mark": "60", "size": "2"}],
                        "sourceActivity": {SOURCE: True},
                        "concentration": {"coin": {"BTC": "1"}, "source": {SOURCE: "1"}},
                    },
                ),
            ]
        )
        await session.commit()
        report = (await paper_quality(session, 1, ACCOUNT))["accounts"][0]
        assert report["result"] is None
        latest = report["exposure"]["latest"]
        assert latest["gross"] == latest["unknown"] == 120
        assert latest["outsideShare"] is None and latest["largestMarket"] == "BTC"
        assert SOURCE not in str(jsonable_encoder(report))


async def test_older_equity_and_mismatched_marks_do_not_extend_the_split(integration_sessionmaker):
    now = datetime.now(UTC)
    first, last = now - timedelta(minutes=11), now - timedelta(minutes=6)
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=STARTED_AT), allocation(ACCOUNT, False))
        session.add(
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT, recorded_at=now - timedelta(hours=12), equity_usd=999
            )
        )
        await sample(session, first, 98)
        session.add(
            PaperAttributionPoint(
                account_key=ACCOUNT,
                balance_epoch=1,
                boundary=False,
                observed_at=first + timedelta(minutes=2),
                state={"equity": None, "issue": "Stale mark for BTC"},
            )
        )
        await sample(session, last, 102)
        await sample(session, now - timedelta(minutes=1), 104)
        current = await session.scalar(
            select(PaperAccountEquitySnapshot).order_by(
                PaperAccountEquitySnapshot.recorded_at.desc()
            )
        )
        current.equity_usd = 1005
        await session.commit()
        report = (await paper_quality(session, 1, ACCOUNT))["accounts"][0]
        result = report["result"]
        assert result["partialWindow"] and result["equityChange"] == 4
        assert report["valuations"] == {"samples": 4, "missing": 1, "stale": 1, "unmatched": 1}
        assert result["firstMark"] == first and result["lastMark"] == last
        assert report["firstMark"] < first and report["lastMark"] > last
        assert report["exposure"]["gaps"]
        assert report["exposure"]["latest"] is None


async def test_late_funding_and_external_flow_use_booking_time(integration_sessionmaker):
    now = datetime.now(UTC)
    held = position(opened_at=STARTED_AT)
    async with integration_sessionmaker() as session:
        await seed(session, held, allocation(ACCOUNT, True))
        await sample(session, now - timedelta(minutes=6), 100)
        owner = await session.get(PaperTradingAccount, ACCOUNT)
        await book_paper_cash_change(
            session,
            account_key=ACCOUNT,
            epoch=owner.balance_epoch,
            kind="external",
            reference="test",
            amount=D(20),
            reason="Deposit",
            actor="test",
        )
        session.add(
            PaperFundingPayment(
                account_key=ACCOUNT,
                position_id=held.id,
                source_wallet=SOURCE,
                coin="BTC",
                side="long",
                funding_time=now - timedelta(days=2),
                funding_rate=D("0.01"),
                size=1,
                price=100,
                amount_usd=-1,
            )
        )
        owner.funding_usd -= 1
        owner.cash_balance_usd -= 1
        await session.commit()
        await sample(session, now - timedelta(minutes=1), 102)
        result = (await paper_quality(session, 1, ACCOUNT))["accounts"][0]["result"]
        assert result["external"] == 20 and result["funding"] == -1
        assert result["equityChange"] == 21 and result["carried"] == 1
        assert not result["partial"] and result["residual"] == 0


async def test_risk_uses_the_accounts_observed_selection_and_ignores_timers(
    integration_sessionmaker,
):
    now = datetime.now(UTC)
    other = position(opened_at=STARTED_AT)
    other.account_key = "second"
    other.source_retained_at = STARTED_AT
    first = position(opened_at=STARTED_AT)
    first.manual_close_requested_at = now - timedelta(minutes=2)
    async with integration_sessionmaker() as session:
        await seed(session, account(key="second"))
        session.add_all([first, other, allocation(ACCOUNT, False), allocation("second", True)])
        owner = await session.get(PaperTradingAccount, ACCOUNT)
        owner.exit_only_at = now
        owner.exit_only_reason = "daily_loss_limit"
        await session.commit()
        await sample(session, now - timedelta(minutes=6), 100)
        await sample(session, now - timedelta(minutes=1), 101)
        # A refresh after the last mark cannot rewrite its allocation.
        current = await session.scalar(
            select(PaperCopyAllocation).where(PaperCopyAllocation.account_key == ACCOUNT)
        )
        current.active = True
        await session.commit()
    async with integration_sessionmaker() as session:
        report = await paper_quality(session, 1, ACCOUNT, "second")
        a, b = report["accounts"]
        assert a["exitOnly"] and a["pendingExits"] == 1
        assert a["exposure"]["latest"]["outsideShare"] == "1"
        assert b["exposure"]["latest"]["outsideShare"] == "0"
        assert a["exposure"]["latest"]["outside"] == "101"
        assert a["exposure"]["outsideHours"] == D(1) / 12
        assert a["exposure"]["notionalHours"] == D(100) / 12
        assert b["exposure"]["notionalHours"] == 0
        assert SOURCE not in str(jsonable_encoder(report))


async def test_unknown_allocation_and_flat_account_have_no_percentage(integration_sessionmaker):
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        await seed(session, account(key="flat"), position(opened_at=STARTED_AT))
        await sample(session, now - timedelta(minutes=6), 100)
        await sample(session, now - timedelta(minutes=1), 102)
        a, b = (await paper_quality(session, 1, ACCOUNT, "flat"))["accounts"]
        assert a["exposure"]["latest"]["unknown"] == "102"
        assert a["exposure"]["latest"]["outsideShare"] is None
        assert a["exposure"]["notionalHours"] is None
        assert b["exposure"]["latest"]["gross"] == "0"
        assert b["exposure"]["latest"]["outsideShare"] is None
        assert b["exposure"]["notionalHours"] == 0
