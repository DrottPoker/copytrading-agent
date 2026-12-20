from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.cli.copy_audit import report
from app.db.models import (
    PaperCopyFill,
    PaperFundingExposure,
    PaperFundingHour,
    PaperFundingPayment,
    PaperTradingAccount,
)
from app.services.decision_history import digest

from .test_paper_copy_activation import ACCOUNT, SOURCE, seed, source_fill, stored_fill
from .test_strategy_scoring import closed_trade

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_reconstructed_close_is_not_proof_of_visibility(integration_sessionmaker):
    now = datetime.now(UTC)
    received = now - timedelta(seconds=5)
    close = stored_fill(
        source_fill(
            "end", at=now - timedelta(seconds=3), direction="Close Long", start_position="1"
        )
    )
    async with integration_sessionmaker() as session:
        await seed(
            session, close, closed_trade(SOURCE, 1, closed_at_ms=close.timestamp_ms, net_pnl="1")
        )
        for index, end in enumerate((now.isoformat(), "damaged")):
            session.add(
                PaperCopyFill(
                    account_key=ACCOUNT,
                    source_wallet=SOURCE,
                    source_fill_id=str(index),
                    coin="BTC",
                    action="open",
                    side="long",
                    sequence_index=0,
                    filled_at=received,
                    raw_payload={
                        "trace": {"firstReceivedAt": received.isoformat(), "decidedAt": end}
                    },
                )
            )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, received, now + timedelta(minutes=1))
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
    assert result.pop("digest") == digest(result)
    (entries,) = result["entries"]
    assert entries["parts"] == 2 and entries["unclassified"] == 1
    assert entries["received_before"] == entries["late_positions"] == 1
    assert entries["visible_close_violations"] == 0
    assert entries["missing_evidence"] == 2 and entries["checked_open"] == 0
    assert result["version"] == 3
    assert result["executionEvents"]["missing"] == 2
    assert result["fundingCoverage"]["held_hours"] == 0
    assert result["currentLedger"]["accounts"] == 1
    assert result["currentLedger"]["cash_mismatches"] == 0
    assert result["currentPendingExits"] == {"count": 0, "oldest": None}
    timing, increases = result["timing"]
    assert timing["kind"] == "all" and increases["kind"] == "increase"
    assert timing["timed"] == 1 and timing["decision_seconds"] == [5, 5, 5]
    assert SOURCE not in str(result)


async def test_timing_rollups_keep_retries_and_expired_signals_separate(integration_sessionmaker):
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        await seed(session)
        for i, (path, reason) in enumerate(
            [
                ("realtime", "paper_valuation_unavailable"),
                ("retry", None),
                ("recovery", "recovery_entry_expired"),
            ]
        ):
            session.add(
                PaperCopyFill(
                    account_key=ACCOUNT,
                    source_wallet=SOURCE,
                    source_fill_id=str(i),
                    coin="BTC",
                    action="skip" if reason else "reduce",
                    skipped_reason=reason,
                    side="long",
                    sequence_index=0,
                    filled_at=now,
                    raw_payload={
                        "trace": {
                            "paperPath": path,
                            "firstReceivedAt": now.isoformat(),
                            "decidedAt": (now + timedelta(seconds=i + 1)).isoformat(),
                        },
                        "diagnostics": {"valuation": {"coin": "BTC", "reason": "stale_mark"}},
                    },
                )
            )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, now - timedelta(seconds=5), now + timedelta(minutes=1))
    totals = {r["path"]: r for r in result["timing"] if r["kind"] == "all"}
    assert totals["retry"]["source_signals"] == 0
    assert totals["realtime"]["decision_seconds"] == [1, 1, 1]
    assert totals["recovery"]["expired_signals"] == 1
    assert totals["realtime"]["valuation_signals"] == 1
    assert result["valuation"][0]["market"] == "BTC"
    assert sum(r["parts"] for r in result["skips"]) == 2
    assert SOURCE not in str(result)


async def test_week_requires_ordered_clocks_and_keeps_retries_out_of_exit_samples(
    integration_sessionmaker,
):
    stop = datetime.now(UTC) - timedelta(minutes=1)
    start = stop - timedelta(days=7)
    async with integration_sessionmaker() as session:
        await seed(session)
        for day in range(7):
            received = start + timedelta(days=day, hours=1)
            for kind, engine, path, seconds in (
                ("open", "release", "realtime", 1),
                ("reduce", "release", "realtime", 2),
                ("close", "release", "retry", 60),
                ("skip", "other", "realtime", 10),
            ):
                if day == 6 and kind == "reduce":
                    continue
                trace = {
                    "paperPath": path,
                    "firstReceivedAt": received.isoformat(),
                    "queueAdmittedAt": received.isoformat(),
                    "claimedAt": received.isoformat(),
                    "decidedAt": (received + timedelta(seconds=seconds)).isoformat(),
                }
                session.add(
                    PaperCopyFill(
                        account_key=ACCOUNT,
                        balance_epoch=1,
                        source_wallet=SOURCE,
                        source_fill_id=f"{kind}-{day}",
                        coin="BTC",
                        action=kind,
                        side="long",
                        sequence_index=0,
                        filled_at=received,
                        created_at=received,
                        raw_payload={"trace": trace, "diagnostics": {"engineVersion": engine}},
                    )
                )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, start, stop, engine="release")
        groups = result["weeklyLatency"]["groups"]
        assert groups["all"]["parts"] == groups["all"]["complete_clocks"] == 13
        assert groups["exit"]["active_days"] == 6
        assert groups["exit"]["decision_seconds"] == [2, 2, 2]
        assert groups["exit"]["status"] == "above_or_at_target"
        assert groups["increase"]["status"] == "observed_below_target"
        assert result["fundingCoverage"]["hours_without_exposures"] == 168
        assert result["executionEvents"]["events"] == 27
        assert result["executionEvents"]["recorded_after_window"] == 27
        assert result["executionEvents"]["changed"] == 0
    async with integration_sessionmaker() as session:
        result = await report(session, stop - timedelta(days=1), stop, engine="release")
        groups = result["weeklyLatency"]["groups"]
        assert groups["exit"]["status"] == "no_samples"
        assert groups["increase"]["status"] == "partial_window"
    async with integration_sessionmaker() as session:
        with pytest.raises(ValueError, match="snapshot"):
            await report(session, start, stop + timedelta(hours=1), engine="release")


async def test_funding_coverage_includes_captured_hours_and_separates_old_debt(
    integration_sessionmaker,
):
    stop = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = stop - timedelta(hours=3)
    async with integration_sessionmaker() as session:
        await seed(session)
        for i, status in enumerate(("pending", "captured", "pending", "settled", "pending")):
            boundary = start + timedelta(hours=i - 1)
            session.add(
                PaperFundingExposure(
                    position_id=uuid4(),
                    account_key=ACCOUNT,
                    source_wallet=SOURCE,
                    epoch=1,
                    coin="BTC",
                    side="long",
                    size=1,
                    boundary=boundary,
                    status=status,
                )
            )
            if i in (2, 3):
                session.add(
                    PaperFundingHour(
                        coin="BTC",
                        boundary=boundary,
                        rate=0,
                        oracle=100,
                        observed_at=boundary - timedelta(seconds=31 if i == 2 else 30),
                    )
                )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, start, stop, engine="new")
    assert [r["exposures"] for r in result["pendingFunding"]] == [1, 1]
    evidence = result["fundingCoverage"]
    assert evidence["held_hours"] == evidence["exposures"] == 3
    assert evidence["missing_oracles"] == evidence["invalid_oracles"] == 1
    assert evidence["missing_rates"] == 1
    assert evidence["unresolved"] == evidence["overdue"] == 2
    assert evidence["payments"] == 0 and evidence["mismatches"] == 1
    assert all(r["status"] == "no_samples" for r in result["weeklyLatency"]["groups"].values())


async def test_bad_ingress_clock_cannot_qualify_a_week(integration_sessionmaker):
    stop = datetime.now(UTC)
    start = stop - timedelta(days=7)
    async with integration_sessionmaker() as session:
        await seed(session)
        for day in range(7):
            at = start + timedelta(days=day, minutes=1)
            stamp = at.isoformat()
            trace = {
                "firstReceivedAt": stamp,
                "queueAdmittedAt": stamp,
                "claimedAt": stamp,
                "decidedAt": stamp,
                "paperPath": "realtime",
            }
            if day == 0:
                trace["claimedAt"] = at.replace(tzinfo=None).isoformat()
            if day == 1:
                trace["decidedAt"] = "infinity"
            if day == 2:
                trace["firstReceivedAt"] = (at + timedelta(seconds=1)).isoformat()
            session.add(
                PaperCopyFill(
                    account_key=ACCOUNT,
                    source_wallet=SOURCE,
                    source_fill_id=f"bad-{day}",
                    coin="BTC",
                    action="close",
                    side="long",
                    sequence_index=0,
                    filled_at=at,
                    created_at=at,
                    raw_payload={"trace": trace, "diagnostics": {"engineVersion": "bad"}},
                )
            )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, start, stop, engine="bad")
    exits = result["weeklyLatency"]["groups"]["exit"]
    assert exits["complete_clocks"] == 4 and exits["reversed"] == 1
    assert exits["status"] == "incomplete_clocks"


@pytest.mark.parametrize(("delta", "mismatches"), [("1e-22", 0), ("0.01", 0), ("-0.011", 1)])
async def test_exact_funding_differences_are_distinct_from_cash_tolerance(
    integration_sessionmaker, delta, mismatches
):
    async with integration_sessionmaker() as session:
        await seed(session)
        owner = await session.get(PaperTradingAccount, ACCOUNT)
        owner.funding_usd = Decimal(delta)
        await session.commit()
    async with integration_sessionmaker() as session:
        stop = datetime.now(UTC)
        ledger = (await report(session, stop - timedelta(days=1), stop))["currentLedger"]
    assert ledger["funding_differences"] == 1
    assert ledger["funding_mismatches"] == mismatches
    assert ledger["payment_event_mismatches"] == 0


async def test_settled_funding_has_matching_payment_and_cash_event(integration_sessionmaker):
    stop = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    boundary = stop - timedelta(hours=1)
    position = dict(
        position_id=uuid4(),
        account_key=ACCOUNT,
        source_wallet=SOURCE,
        coin="BTC",
        side="long",
        size=1,
    )
    async with integration_sessionmaker() as session:
        await seed(session)
        owner = await session.get(PaperTradingAccount, ACCOUNT)
        owner.funding_usd = Decimal("-1")
        owner.cash_balance_usd -= 1
        session.add_all(
            [
                PaperFundingExposure(**position, boundary=boundary, epoch=1, status="settled"),
                PaperFundingHour(
                    coin="BTC",
                    boundary=boundary,
                    observed_at=boundary,
                    oracle=100,
                    rate=Decimal("0.01"),
                ),
                PaperFundingPayment(
                    **position,
                    funding_time=boundary,
                    funding_rate=Decimal("0.01"),
                    price=100,
                    amount_usd=-1,
                ),
            ]
        )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, boundary, stop)
    evidence = result["fundingCoverage"]
    assert evidence["payments"] == evidence["settled"] == 1
    assert evidence["mismatches"] == evidence["orphan_payments"] == 0
    ledger = result["currentLedger"]
    assert ledger["funding_differences"] == ledger["payment_event_mismatches"] == 0
    assert ledger["cash_mismatches"] == 0
