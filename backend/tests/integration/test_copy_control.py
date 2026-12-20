"""Compare both engines on identical snapshots without a signer or exchange connection."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.db.models import PaperBookDepth, PaperCopyFill, PaperPosition, TradingOrder, WalletFill
from app.services import live_copy_service as live
from app.services.copy_parity import current_parity_gaps
from app.services.copy_policy import copy_policy_fingerprint
from app.services.copy_signal_service import ExecutionMarketPrices
from app.services.copy_types import CopyBatchResult
from app.services.paper_execution_simulator import parse_order_book
from app.services.paper_trading_service import apply_paper_fill_part, paper_trading_policy
from app.services.trading_core import TradeIntent

from . import test_copy_sizing_and_risk as fixture
from .test_paper_simulation import close_part, position, source_state

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Recorder:
    def __init__(self):
        self.intents: list[TradeIntent] = []

    async def record(self, session, *, intent, **kwargs):
        self.intents.append(intent)
        return CopyBatchResult(processed_fills=1)


def snapshot(*, side="long", slippage=20, active=True, price="100", start="0", size="10"):
    now = datetime.now(UTC)
    return dict(
        allocation=replace(fixture.paper_allocation(), active=active),
        fill={**fixture.paper_fill(fill_id="source-event", coin="BTC"), "price": price},
        part=fixture.paper_part(start_position=start, size=size, side=side),
        source_account_state=source_state(holds=True),
        source_perp_equity=D("10000"),
        source_leverages={"BTC": D("10")},
        market_prices=ExecutionMarketPrices(prices={"BTC": D(100)}, sources={"BTC": "test"}),
        settings=Settings(_env_file=None).model_copy(
            update={
                "live_trading_enabled": True,
                "live_trading_limit_slippage_bps": D(slippage),
                "paper_copy_order_book_fills": True,
            }
        ),
        first_observed_at=now,
    )


def book(ask="100", depth="10"):
    return parse_order_book(
        {
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "levels": [[{"px": "99.99", "sz": depth}], [{"px": ask, "sz": depth}]],
        }
    )


async def replay(
    session, monkeypatch, event, *, occupied=False, pending=None, ask="100", depth="10"
):
    paper = fixture.paper_account()
    account = fixture.live_account()
    account.config_payload = {
        "lastReconciliation": {"unifiedEquityUsd": "1000", "unifiedAvailableUsd": "1000"}
    }
    session.add_all(
        [paper, account, fixture.watched(fixture.SOURCE), fixture.watched(fixture.OTHER_SOURCE)]
    )
    await session.flush()
    if pending:
        session.add(
            TradingOrder(
                account_key=account.key,
                account_type="live",
                source_wallet=fixture.OTHER_SOURCE,
                source_fill_id="pending",
                sequence_index=0,
                client_order_id="pending-entry",
                coin="BTC",
                action="open",
                side="long",
                is_buy=True,
                reduce_only=False,
                order_type="ioc",
                status=pending,
                requested_size=D(1),
                requested_notional_usd=D(100),
                filled_size=D(1) if pending == "filled" else D(0),
                filled_notional_usd=D(100) if pending == "filled" else D(0),
                fee_usd=D(0),
            )
        )
        await session.flush()
    if occupied:
        owner = fixture.position(source_wallet=fixture.OTHER_SOURCE, notional="100")
        owner.coin = "BTC"
        session.add_all(
            [
                owner,
                PaperPosition(
                    account_key=paper.key,
                    source_wallet=owner.source_wallet,
                    coin="BTC",
                    side=owner.side,
                    size=owner.size,
                    entry_price=owner.entry_price,
                    notional_usd=owner.notional_usd,
                    leverage=owner.leverage,
                    margin_mode=owner.margin_mode,
                    margin_usd=owner.margin_usd,
                    fee_usd=D(0),
                    opened_at=owner.opened_at,
                ),
            ]
        )
        await session.flush()
    recorder = Recorder()
    monkeypatch.setattr(live, "submit_live_copy_intent", recorder.record)
    current = dict(event)
    observed = current.pop("first_observed_at")
    admission = live.evaluate_live_entry_admission(
        current["fill"], first_observed_at=observed, settings=current["settings"]
    )
    try:
        result = await live.apply_live_open_part(
            session, account=account, trading_client=object(), entry_admission=admission, **current
        )
        reason = next(iter(result.skip_reasons), None)
    except (live.LiveCopyPartTerminal, live.LiveCopyPartDeferred) as exc:
        reason = exc.reason
    await apply_paper_fill_part(
        session, account=paper, order_book=book(ask, depth), mark_prices={"BTC": D("100")}, **event
    )
    await session.flush()
    row = (await session.scalars(select(PaperCopyFill))).one()
    assert (
        await session.scalar(
            select(TradingOrder).where(
                TradingOrder.source_wallet == fixture.SOURCE, TradingOrder.order_type != "skip"
            )
        )
        is None
    )
    return row, recorder.intents, reason


@pytest.mark.parametrize(
    "visibility", ["committed", "uncommitted", "partial", "truncated", "corrected"]
)
async def test_entry_checks_the_last_visible_source_close(
    integration_sessionmaker, monkeypatch, visibility
):
    event = snapshot()
    start = datetime.now(UTC) - timedelta(seconds=5)
    event["first_observed_at"] = start + timedelta(milliseconds=380)
    event["fill"].update(
        timestampMs=int(start.timestamp() * 1000),
        size="10",
        rawJson={"dir": "Open Long", "startPosition": "0"},
    )

    def trade(key, offset, held, size):
        return WalletFill(
            wallet_address=fixture.SOURCE,
            external_fill_id=key,
            coin="BTC",
            timestamp_ms=event["fill"]["timestampMs"] + offset,
            received_at=start + timedelta(milliseconds=offset + 380),
            price=D(100),
            size=D(size),
            side="sell" if held else "buy",
            raw_json={"dir": "Close Long" if held else "Open Long", "startPosition": str(held)},
        )

    async with integration_sessionmaker() as writer, integration_sessionmaker() as session:
        writer.add_all([trade("source-event", 0, 0, 10), trade("exit-a", 1129, 10, 4)])
        await writer.commit()
        if visibility == "truncated":
            monkeypatch.setattr("app.services.source_entry.MAX_EVENTS", 1)
        if visibility == "corrected":
            event["fill"]["price"] = "100.01"
        if visibility in {"committed", "uncommitted"}:
            writer.add(trade("exit-b", 1199, 6, 6))
            await writer.flush()
            if visibility == "committed":
                await writer.commit()
        row, intents, reason = await replay(session, monkeypatch, event)
        check = row.raw_payload["diagnostics"]["sourceCheck"]
        if visibility in {"committed", "truncated", "corrected"}:
            expected = (
                "source_position_already_closed"
                if visibility == "committed"
                else "source_lifecycle_unknown"
            )
            assert row.skipped_reason == expected
            assert reason == f"live_{expected}"
            assert check["status"] == ("closed" if visibility == "committed" else "unknown")
            skipped = (await session.scalars(select(TradingOrder))).one()
            assert skipped.order_type == "skip" and skipped.requested_size == 0
            live_check = skipped.raw_payload["executionTrace"]["sourceCheck"]
            for key in ("status", "candidate", "through", "rows", "truncated"):
                assert live_check[key] == check[key]
            assert not intents and row.fee_usd == 0
            assert await session.scalar(select(PaperPosition)) is None
            assert await session.scalar(select(PaperBookDepth)) is None
        else:
            assert row.action == "open" and len(intents) == 1
            assert check["status"] == "open"


@pytest.mark.parametrize(
    ("side", "size", "depth"),
    [("long", "10", "10"), ("short", "0.1", "10"), ("long", "10", "0.01")],
)
async def test_same_wire_order_before_a_partial_or_complete_fill(
    integration_sessionmaker, monkeypatch, side, size, depth
):
    async with integration_sessionmaker() as session:
        row, intents, reason = await replay(
            session, monkeypatch, snapshot(side=side, size=size), depth=depth
        )
        assert reason is None and row.skipped_reason is None
        (intent,) = intents
        audit = row.raw_payload["tradeIntent"]["sizing"]
        assert audit["inputFingerprint"] == intent.sizing_audit["inputFingerprint"]
        assert audit["policyFingerprint"] == row.policy_fingerprint
        assert audit["sourceRank"] == 1 and D(audit["sourceScore"]) == 90
        actual = row.raw_payload["paper"]["orderBookFill"]
        assert (intent.action, intent.side, intent.margin_mode) == (
            row.action,
            row.side,
            row.raw_payload["tradeIntent"]["marginMode"],
        )
        assert intent.size == D(actual["requestedSize"])
        assert intent.limit_price == D(actual["limitPrice"])
        assert row.size == min(intent.size, D(depth))
        assert intent.notional_usd == D(row.raw_payload["tradeIntent"]["sizing"]["wireNotionalUsd"])
        assert actual["partial"] == (D(depth) < intent.size)


@pytest.mark.parametrize(
    ("change", "paper_reason", "live_reason"),
    [
        ("owner", "paper_market_reserved_by_other_source", "live_market_reserved_by_other_source"),
        ("drift", "price_drift_too_high", "live_price_drift_too_high"),
        ("retained", "retained_source_new_position_blocked", "live_allocation_inactive"),
        ("late", "preexisting_source_position", "live_preexisting_source_add"),
        ("leverage", "source_leverage_missing", "live_source_leverage_missing"),
        ("margin", "source_margin_mode_missing", "live_source_margin_mode_missing"),
        ("invalid", "source_leverage_invalid", "live_source_leverage_invalid"),
        (
            "observation",
            "source_fill_first_observation_missing",
            "live_source_fill_first_observation_missing",
        ),
    ],
)
async def test_no_order_when_either_control_lacks_entry_permission(
    integration_sessionmaker, monkeypatch, change, paper_reason, live_reason
):
    event = snapshot(
        active=change != "retained",
        price="90" if change == "drift" else "100",
        start="1" if change == "late" else "0",
    )
    if change == "leverage":
        event["source_leverages"] = {}
    if change == "invalid":
        event["source_leverages"] = {"BTC": D("1.5")}
    if change == "margin":
        event["source_account_state"] = replace(
            event["source_account_state"], margin_mode_by_coin={}
        )
    if change == "observation":
        event["first_observed_at"] = None
    async with integration_sessionmaker() as session:
        row, intents, reason = await replay(session, monkeypatch, event, occupied=change == "owner")
        assert not intents
        assert (row.skipped_reason, reason) == (paper_reason, live_reason)


@pytest.mark.parametrize("bps", [10, 20])
async def test_slippage_changes_the_policy_and_ioc_outcome(
    integration_sessionmaker, monkeypatch, bps
):
    event = snapshot(slippage=bps, size="50")
    async with integration_sessionmaker() as session:
        row, intents, reason = await replay(session, monkeypatch, event, ask="100.15")
        assert reason is None
        (intent,) = intents
        assert row.policy_fingerprint == copy_policy_fingerprint(event["settings"])
        assert row.policy_fingerprint != copy_policy_fingerprint(
            snapshot(slippage=30 - bps)["settings"]
        )
        assert intent.limit_price == D("100") + D(bps) / 100
        assert paper_trading_policy(event["settings"]).order_book_limit_bps == bps
        assert D(row.raw_payload["policy"]["orderBookLimitBps"]) == bps
        assert intent.size == 1
        if bps == 10:
            assert row.skipped_reason == "paper_ioc_unfilled"
        else:
            assert row.size == 1 and row.price == D("100.15")


@pytest.mark.parametrize(
    ("ratio", "minimum", "allowed"),
    [("1", 10, True), ("0.5", 10, True), ("0.11", 12, False), ("0.1001", 10, False)],
)
async def test_retained_exits_share_minimum_and_limit_and_ignore_other_owners(
    integration_sessionmaker, monkeypatch, ratio, minimum, allowed
):
    event = snapshot(active=False)
    event.update(part=close_part(ratio), source_leverages={}, source_perp_equity=D(0))
    event["settings"] = event["settings"].model_copy(
        update={"live_trading_min_order_notional_usd": D(minimum)}
    )
    recorder = Recorder()
    monkeypatch.setattr(live, "submit_live_copy_intent", recorder.record)
    async with integration_sessionmaker() as session:
        paper = fixture.paper_account()
        account = fixture.live_account()
        session.add_all(
            [paper, account, fixture.watched(fixture.SOURCE), fixture.watched(fixture.OTHER_SOURCE)]
        )
        await session.flush()
        for source in [fixture.SOURCE, fixture.OTHER_SOURCE]:
            session.add(position(account_key=paper.key, source_wallet=source, margin_mode="cross"))
        owner = fixture.position(source_wallet=fixture.SOURCE, notional="100")
        session.add(owner)
        await session.flush()
        # The older shared market must freeze increases until one source remains.
        add = snapshot(start="100", size="100")
        add["fill"]["externalFillId"] = "legacy-add"
        blocked = await apply_paper_fill_part(
            session, account=paper, order_book=book(), mark_prices={"BTC": D(100)}, **add
        )
        assert blocked.skip_reasons == {"paper_market_reserved_by_other_source": 1}
        current = dict(event)
        current.pop("first_observed_at")
        live_result = await live.apply_live_close_part(
            session, account=account, trading_client=object(), **current
        )
        await apply_paper_fill_part(
            session, account=paper, order_book=book(), mark_prices={"BTC": D(100)}, **event
        )
        await session.flush()
        row = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.source_fill_id == "source-event")
        )
        if allowed:
            (intent,) = recorder.intents
            assert intent.reduce_only and row.size == intent.size == D(ratio)
            assert D(row.raw_payload["paper"]["orderBookFill"]["limitPrice"]) == intent.limit_price
        else:
            assert not recorder.intents
            assert live_result.skip_reasons == {"live_close_below_min_order_notional": 1}
            assert row.skipped_reason == "close_below_min_order_notional"
        assert await session.scalar(
            select(PaperPosition.size).where(PaperPosition.source_wallet == fixture.OTHER_SOURCE)
        ) == D(1)
        repeated = await apply_paper_fill_part(
            session, account=paper, order_book=book(), mark_prices={"BTC": D(100)}, **event
        )
        assert repeated == CopyBatchResult()


@pytest.mark.parametrize("status", ["ready", "uncertain", "filled", "canceled"])
async def test_live_reserves_unconfirmed_order_until_reconciliation(
    integration_sessionmaker, monkeypatch, status
):
    async with integration_sessionmaker() as session:
        row, intents, reason = await replay(session, monkeypatch, snapshot(), pending=status)
        assert row.action == "open"
        if status == "canceled":
            assert reason is None and len(intents) == 1
        else:
            assert reason == "live_market_reserved_by_other_source" and not intents
            assert "live_order_reservations" in {gap.key for gap in current_parity_gaps()}


async def test_fresh_receipt_cannot_bypass_decision_deadline(integration_sessionmaker, monkeypatch):
    event = snapshot()
    event["settings"] = event["settings"].model_copy(
        update={"trading_copy_max_decision_age_seconds": 1}
    )
    event["fill"]["timestampMs"] = int(event["first_observed_at"].timestamp() * 1000) - 5000
    async with integration_sessionmaker() as session:
        row, intents, reason = await replay(session, monkeypatch, event)
        assert not intents
        assert row.skipped_reason == "decision_deadline_exceeded"
        assert reason == "live_decision_deadline_exceeded"
