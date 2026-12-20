"""Marked risk and delayed settlement across transactions and restarts."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from app.db.models import (
    PaperAccountEquitySnapshot,
    PaperAttributionPoint,
    PaperCopyFill,
    PaperFundingExposure,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
    TradingFundingPayment,
)
from app.services import paper_risk_service as risk
from app.services import paper_trading_service as paper
from app.services.copy_risk_rules import HARD_STOP_RULE
from app.services.live_order_submission import live_source_net_loss_usd
from app.services.paper_funding import store_quotes
from app.services.paper_liquidity import reduce_paper_position
from app.services.paper_opportunities import events
from app.services.paper_risk_service import (
    LockedEntryInputs,
    PaperRiskLoopState,
    paper_source_net_loss_usd,
    refresh_paper_loss_limits,
    run_paper_liquidations,
    run_paper_risk_once,
    simulated_position,
)
from app.services.risk_quotes import parse_contexts

from . import test_copy_sizing_and_risk as live
from . import test_paper_simulation as sim

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Market:
    mark = "100"
    published = False

    async def meta_and_asset_ctxs(self, *, dex, timing=None):
        return [
            {"universe": [{"name": "BTC", "maxLeverage": 20}]},
            [{"markPx": self.mark, "midPx": "125", "oraclePx": "90"}],
        ]

    async def funding_history(self, *, coin, start_time_ms):
        if not self.published:
            return []
        return [{"coin": coin, "time": start_time_ms + 40, "fundingRate": "0.0001"}]


@pytest.mark.parametrize("outcome", ["fresh", "expired", "missing", "timeout"])
async def test_risk_pass_retries_expired_marks_once_outside_locks(
    integration_sessionmaker, monkeypatch, caplog, outcome
):
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position())
    caplog.set_level(logging.INFO, logger=risk.__name__)
    original = risk.risk_market_inputs
    attempts = 0

    async def delayed(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            async with integration_sessionmaker() as writer:
                await writer.scalar(select(PaperTradingAccount).with_for_update(nowait=True))
                position = await writer.scalar(select(PaperPosition).with_for_update(nowait=True))
                position.size = D(2)
                await writer.commit()
            if outcome == "timeout":
                raise TimeoutError
        fees, quotes, books = await original(*args)
        if attempts == 1 or outcome == "expired":
            quotes["BTC"] = replace(
                quotes["BTC"], requested_at=datetime.now(UTC) - timedelta(seconds=5)
            )
        elif outcome == "missing":
            quotes.clear()
        return fees, quotes, books

    monkeypatch.setattr(risk, "risk_market_inputs", delayed)
    market = Market()
    market.mark = "105"
    result = await run_paper_risk_once(
        integration_sessionmaker,
        client=market,
        settings=sim.settings(paper_copy_funding_enabled=False),
        state=PaperRiskLoopState(),
    )
    assert attempts == 2 and result.snapshots == int(outcome == "fresh")
    assert "btc_expired=True" in caplog.text and "retry=True" in caplog.text
    async with integration_sessionmaker() as session:
        account = await session.get(PaperTradingAccount, sim.ACCOUNT)
        samples = list(await session.scalars(select(PaperAttributionPoint)))
        assert len(samples) == 1
        if outcome == "fresh":
            assert account.valuation_issue is None
            assert account.last_marked_equity_usd == 1010
        else:
            assert account.valuation_issue == (
                "Missing mark for BTC" if outcome == "missing" else "Stale mark for BTC"
            )
            assert samples[0].state["equity"] is None
            assert await session.scalar(select(PaperAccountEquitySnapshot)) is None


async def test_stale_benchmark_without_a_position_does_not_invalidate_cash(
    integration_sessionmaker,
):
    async with integration_sessionmaker() as session:
        await sim.seed(session)
        old = datetime.now(UTC) - timedelta(minutes=1)
        quotes = parse_contexts(
            await Market().meta_and_asset_ctxs(dex=None),
            dex="",
            dex_index=None,
            received_at=old,
            requested_at=old,
        )
        count = await risk.record_paper_equity_snapshots(
            session,
            mark_prices={"BTC": D(100)},
            quotes=quotes,
            now=datetime.now(UTC),
            settings=sim.settings(),
        )
        await session.commit()
        row = await session.scalar(select(PaperAccountEquitySnapshot))
        assert count == 1 and row.equity_usd == 1000 and row.btc_price is None


async def test_delayed_dex_expires_only_the_first_response(integration_sessionmaker, monkeypatch):
    from app.services import risk_quotes

    class Clock:
        at = datetime.now(UTC)

        @classmethod
        def now(cls, tz):
            return cls.at

    class Delayed(Market):
        calls = []

        async def perp_dexs(self):
            return [None, {"name": "xyz"}]

        async def meta_and_asset_ctxs(self, *, dex, timing):
            self.calls.append(dex)
            if dex == "xyz":
                Clock.at += timedelta(seconds=3)
                timing.dispatched_at = Clock.at
                return [{"universe": [{"name": "xyz:ETH", "maxLeverage": 20}]}, [{"markPx": "105"}]]
            self.mark = "104" if len(self.calls) > 1 else "99"
            return await super().meta_and_asset_ctxs(dex=dex)

    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position(), sim.position(coin="xyz:ETH"))
    monkeypatch.setattr(risk_quotes, "datetime", Clock)
    monkeypatch.setattr(risk, "datetime", Clock)
    market = Delayed()
    result = await run_paper_risk_once(
        integration_sessionmaker,
        client=market,
        settings=sim.settings(
            paper_copy_funding_enabled=False, paper_copy_liquidation_enabled=False
        ),
        state=PaperRiskLoopState(),
    )
    assert market.calls == [None, "xyz", None]
    assert result.snapshots == 1
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperAccountEquitySnapshot.equity_usd)) == 1009


async def test_periodic_mark_refresh_observes_new_inventory(integration_sessionmaker):
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position())

    class Changed(Market):
        calls = 0

        async def meta_and_asset_ctxs(self, *, dex, timing=None):
            self.calls += 1
            data = await super().meta_and_asset_ctxs(dex=dex)
            if self.calls == 1:
                async with integration_sessionmaker() as writer:
                    writer.add(sim.position(coin="ETH"))
                    await writer.commit()
            else:
                data[0]["universe"].append({"name": "ETH", "maxLeverage": 20})
                data[1].append({"markPx": "112"})
            return data

    market = Changed()
    result = await run_paper_risk_once(
        integration_sessionmaker,
        client=market,
        settings=sim.settings(paper_copy_funding_enabled=False),
        state=PaperRiskLoopState(),
    )
    assert result.snapshots == 1 and market.calls == 2
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperAccountEquitySnapshot.equity_usd)) == 1012


async def test_mark_drop_and_rebound_between_chart_points(integration_sessionmaker):
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position(size=D(10)))
    market = Market()
    state = PaperRiskLoopState()
    for seconds, mark in [(0, "100"), (15, "120"), (30, "60"), (45, "120")]:
        market.mark = mark
        result = await run_paper_risk_once(
            integration_sessionmaker,
            client=market,
            settings=sim.settings(
                paper_copy_liquidation_enabled=False, live_trading_hard_stop_drawdown_pct=D("0.4")
            ),
            now=sim.NOW + timedelta(seconds=seconds),
            state=state,
        )
        assert result.snapshots == int(seconds == 0)
    async with integration_sessionmaker() as session:
        account = await session.get(PaperTradingAccount, sim.ACCOUNT)
        assert account.peak_equity_usd == 1200
        assert account.exit_only_reason == HARD_STOP_RULE
        assert account.exit_only_at == sim.NOW + timedelta(seconds=30)
        assert await session.scalar(select(PaperAccountEquitySnapshot.equity_usd)) == 1000


async def test_missing_dex_mark_blocks_increase_until_repriced(integration_sessionmaker):
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position(coin="xyz:ABC"))
        account = await session.get(PaperTradingAccount, sim.ACCOUNT)
        now = datetime.now(UTC)
        old = now - timedelta(seconds=30)
        quotes = parse_contexts(
            await Market().meta_and_asset_ctxs(dex=None),
            dex="",
            dex_index=None,
            received_at=now,
            requested_at=now,
        )
        quotes.update(
            parse_contexts(
                [{"universe": [{"name": "xyz:ABC", "maxLeverage": 10}]}, [{"markPx": "99"}]],
                dex="xyz",
                dex_index=1,
                received_at=old,
                requested_at=old,
            )
        )
        await sim.apply_open_part(
            session,
            account=account,
            allocation=sim.allocation(),
            fill=sim.source_fill("stale"),
            part=sim.open_part(),
            source_perp_equity=D(10000),
            source_leverages={"BTC": D(10)},
            market_prices=sim.PRICES,
            settings=sim.settings(),
            first_observed_at=now,
            source_account_state=sim.source_state(holds=True),
            risk_quotes=quotes,
        )
        await session.flush()
        assert account.valuation_issue == "Stale mark for xyz:ABC"
        payload = await session.scalar(select(PaperCopyFill.raw_payload))
        assert payload["diagnostics"]["signalId"]
        issue = payload["diagnostics"]["valuation"]
        assert issue["stage"] == "before_risk"
        assert issue["coin"] == "xyz:ABC"
        assert issue["reason"] == "stale_mark"
        assert issue["ageMs"] >= 30000 > issue["maxAgeMs"]
        assert "risk" not in payload["diagnostics"]["partMs"]
        assert (
            await session.scalar(select(PaperCopyFill.skipped_reason))
            == "paper_valuation_unavailable"
        )
        assert (
            await sim.record_paper_equity_snapshots(session, mark_prices={}, now=now, retain=False)
            == 0
        )
        assert account.last_marked_at is None
        await sim.record_paper_equity_snapshots(
            session, mark_prices={"xyz:ABC": D(99)}, now=now, retain=False
        )
        assert account.valuation_issue is None
        assert account.last_marked_at == now


@pytest.mark.parametrize("captured", [True, False])
async def test_late_rate_after_resize_and_close_requires_boundary_oracle(
    integration_sessionmaker, captured, caplog
):
    caplog.set_level(logging.INFO, logger="app.services.paper_funding")
    caplog.set_level(logging.INFO, logger="app.services.paper_risk_service")
    market = Market()
    async with integration_sessionmaker() as session:
        boundary = (
            (await session.scalar(select(func.clock_timestamp())))
            .astimezone(UTC)
            .replace(minute=0, second=0, microsecond=0)
        )
        held = sim.position(size=D(2), funding_through=boundary - timedelta(minutes=40))
        await sim.seed(session, held)
        stamp = boundary + timedelta(seconds=-5 if captured else 1)
        quotes = parse_contexts(
            await market.meta_and_asset_ctxs(dex=None),
            dex="",
            dex_index=None,
            received_at=stamp,
            requested_at=stamp,
        )
        await store_quotes(session, quotes, 2, stamp)
        for size in (3, 1):
            held.size = D(size)
            await session.flush()
        await session.delete(held)
        await session.commit()
    for minute in [2, 3, 4, 6]:
        market.published = minute > 2
        result = await run_paper_risk_once(
            integration_sessionmaker,
            client=market,
            settings=sim.settings(paper_copy_funding_enabled=minute != 3),
            state=PaperRiskLoopState(),
            now=boundary + timedelta(minutes=minute),
        )
        assert result.funding_payments == int(minute == 4 and captured)
    history = [r.message for r in caplog.records if r.message.startswith("Funding history ")]
    assert len(history) == 2
    assert "published=False" in history[0] and "published=True" in history[1]
    assert all("request_ms=" in line and "queue_ms=" in line for line in history)
    settled = [r.message for r in caplog.records if r.message.startswith("Funding settlement ")]
    assert len(settled) == 2 and "payments=0 " in settled[0]
    assert f"payments={int(captured)} " in settled[1]
    assert all("committed=" in line and "risk_transaction_ms=" in line for line in settled)
    assert all("dex=default " in line and sim.SOURCE not in line for line in history + settled)
    async with integration_sessionmaker() as session:
        exposure = await session.scalar(
            select(PaperFundingExposure).where(PaperFundingExposure.boundary == boundary)
        )
        assert exposure.size == 2
        assert exposure.status == ("settled" if captured else "pending")
        assert await session.scalar(select(func.count()).select_from(PaperFundingPayment)) == int(
            captured
        )
        loss = await paper_source_net_loss_usd(
            session,
            account_key=sim.ACCOUNT,
            source_wallet=sim.SOURCE,
            mark_prices={},
            now=boundary + timedelta(minutes=7),
        )
        assert loss == (D("0.018") if captured else 0)
        assert (await session.get(PaperTradingAccount, sim.ACCOUNT)).cash_balance_usd == 1000 - loss


async def test_liquidation_spends_only_remaining_depth_at_book_price(integration_sessionmaker):
    stamp = int(datetime.now(UTC).timestamp() * 1000)
    async with integration_sessionmaker() as session:
        held = sim.position()
        await sim.seed(session, held)
        identity = str(held.id)
        for event, expected in [(stamp, 0), (stamp, 0), (stamp + 1, 1)]:
            book = sim.parse_order_book(
                {
                    "time": event,
                    "levels": [[{"px": "91", "sz": "0.6"}], [{"px": "91.1", "sz": "1"}]],
                }
            )
            count = await run_paper_liquidations(
                session,
                mark_prices={"BTC": D(90)},
                max_leverages={"BTC": 20},
                settings=sim.settings(paper_copy_order_book_fills=True),
                now=sim.NOW,
                books={"BTC": book},
            )
            await session.commit()
            assert count == expected
        assert await session.scalar(select(PaperPosition)) is None
        fills = (
            await session.scalars(select(PaperCopyFill).order_by(PaperCopyFill.sequence_index))
        ).all()
        assert [(f.action, f.price, f.size) for f in fills] == [
            ("reduce", 91, D("0.6")),
            ("liquidation", 91, D("0.4")),
        ]
        assert [f.raw_payload["positionId"] for f in fills] == [identity, identity]
        assert [row["action"] for row in await events(session, sim.ACCOUNT, 1)] == [
            "reduce",
            "liquidation",
        ]
        assert (await session.get(PaperTradingAccount, sim.ACCOUNT)).cash_balance_usd == 991


async def test_live_loss_only_includes_uniquely_matched_funding(integration_sessionmaker):
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add(live.live_account())
        await session.flush()
        item = live.fill(
            fill_id="opening", realized="0", fee="0", filled_at=now - timedelta(hours=2)
        )
        item.action = "open"
        session.add_all(
            [
                item,
                live.fill(
                    fill_id="closing", realized="0", fee="0", filled_at=now - timedelta(minutes=5)
                ),
            ]
        )
        for size in (1, 2, -1):
            session.add(
                TradingFundingPayment(
                    account_key=live.ACCOUNT_KEY,
                    exchange_event_id=str(size),
                    coin="BTC",
                    amount_usd=D("-3"),
                    position_size=D(size),
                    occurred_at=now - timedelta(hours=1),
                    raw_payload={},
                )
            )
        await session.flush()
        assert (
            await live_source_net_loss_usd(
                session, account_key=live.ACCOUNT_KEY, source_wallet=live.SOURCE, now=now
            )
            == 3
        )


async def test_late_funding_uses_retained_share_for_margin_only(integration_sessionmaker):
    market = Market()
    market.published = True
    async with integration_sessionmaker() as session:
        boundary = (
            (await session.scalar(select(func.clock_timestamp())))
            .astimezone(UTC)
            .replace(minute=0, second=0, microsecond=0)
        )
        held = sim.position(size=D(4), funding_through=boundary - timedelta(minutes=40))
        await sim.seed(session, held)
        stamp = boundary - timedelta(seconds=5)
        quotes = parse_contexts(
            await market.meta_and_asset_ctxs(dex=None),
            dex="",
            dex_index=None,
            received_at=stamp,
            requested_at=stamp,
        )
        await store_quotes(session, quotes, 2, stamp)
        await reduce_paper_position(session, held, close_size=D(2), realized_pnl=D(0), fee=D(0))
        await session.flush()
        held.size += D(2)
        await session.commit()
    await run_paper_risk_once(
        integration_sessionmaker,
        client=market,
        settings=sim.settings(paper_copy_liquidation_enabled=False),
        state=PaperRiskLoopState(),
        now=boundary + timedelta(minutes=2),
    )
    async with integration_sessionmaker() as session:
        held = await session.scalar(select(PaperPosition))
        assert held.funding_usd == D("-0.036")
        assert simulated_position(held, max_leverages={}).funding_usd == D("-0.018")
        await reduce_paper_position(session, held, close_size=D(2), realized_pnl=D(0), fee=D(0))
        assert held.funding_usd == D("-0.036")
        assert simulated_position(held, max_leverages={}).funding_usd == D("-0.009")


@pytest.mark.parametrize("days", [1, 7])
async def test_locked_loss_references_expire_at_snapshot_boundary(integration_sessionmaker, days):
    async with integration_sessionmaker() as session:
        start = sim.NOW - timedelta(days=days)
        await sim.seed(
            session,
            *(
                PaperAccountEquitySnapshot(
                    account_key=sim.ACCOUNT,
                    recorded_at=start + timedelta(seconds=offset),
                    equity_usd=D(value),
                )
                for offset, value in [(-1, "1000"), (1, "900")]
            ),
        )
        account = await session.get(PaperTradingAccount, sim.ACCOUNT, with_for_update=True)
        inputs = LockedEntryInputs()
        for seconds, expected in [(0, 1000), (0.999, 1000), (1, 900), (0, 1000)]:
            now = sim.NOW + timedelta(seconds=seconds)
            await refresh_paper_loss_limits(
                session,
                account,
                settings=sim.settings(),
                now=now,
                current_value=D("1000"),
                inputs=inputs,
            )
            refs = inputs.references
            assert (refs.daily if days == 1 else refs.weekly) == expected


async def test_locked_source_loss_includes_future_fills_and_expires_old_fees(
    integration_sessionmaker,
):
    async with integration_sessionmaker() as session:
        await sim.seed(
            session,
            *(
                PaperCopyFill(
                    account_key=sim.ACCOUNT,
                    source_wallet=sim.SOURCE,
                    source_fill_id=key,
                    coin="BTC",
                    action="open",
                    filled_at=stamp,
                    fee_usd=D(fee),
                )
                for key, stamp, fee in [
                    ("old", sim.NOW - timedelta(days=7) + timedelta(seconds=2), 3),
                    ("future", sim.NOW + timedelta(seconds=1), 5),
                ]
            ),
        )
        account = await session.get(PaperTradingAccount, sim.ACCOUNT, with_for_update=True)
        inputs = LockedEntryInputs()
        for seconds, expected in [(0, 3), (1, 8), (2, 8), (2.001, 5), (0, 3)]:
            kwargs = dict(
                account_key=sim.ACCOUNT,
                source_wallet=sim.SOURCE,
                mark_prices={},
                now=sim.NOW + timedelta(seconds=seconds),
                locked_account=account,
                account_positions=[],
            )
            cached = await paper_source_net_loss_usd(session, **kwargs, inputs=inputs)
            assert cached == expected == await paper_source_net_loss_usd(session, **kwargs)


async def test_entry_checks_current_loss_before_the_next_snapshot(integration_sessionmaker):
    async with integration_sessionmaker() as session:
        await sim.seed(
            session,
            sim.position(size=D(10)),
            PaperAccountEquitySnapshot(
                account_key=sim.ACCOUNT, recorded_at=sim.NOW - timedelta(days=1), equity_usd=D(1000)
            ),
        )
        account = await session.get(PaperTradingAccount, sim.ACCOUNT)
        assert (
            await paper_source_net_loss_usd(
                session,
                account_key=sim.ACCOUNT,
                source_wallet=sim.SOURCE,
                mark_prices={},
                now=sim.NOW,
            )
            is None
        )
        reason = await sim.paper_entry_risk_reason(
            session,
            account=account,
            source_wallet=sim.SOURCE,
            mark_prices={"BTC": D(55)},
            equity_usd=D(550),
            now=sim.NOW,
            settings=sim.settings(live_trading_hard_stop_drawdown_pct=D("0.4")),
        )
        assert reason == "paper_hard_stop_drawdown"
        assert account.exit_only_reason == HARD_STOP_RULE
        assert account.peak_equity_usd == 1000


async def test_mark_expires_during_risk_check(integration_sessionmaker, monkeypatch):
    async with integration_sessionmaker() as session:
        await sim.seed(session)
        now = datetime.now(UTC)
        quotes = parse_contexts(
            await Market().meta_and_asset_ctxs(dex=None),
            dex="",
            dex_index=None,
            received_at=now,
            requested_at=now,
        )

        async def expire_quote(*args, **kwargs):
            quotes["BTC"] = replace(quotes["BTC"], requested_at=now - timedelta(seconds=30))

        monkeypatch.setattr(paper, "paper_entry_risk_reason", expire_quote)
        await sim.apply_open_part(
            session,
            account=await session.get(PaperTradingAccount, sim.ACCOUNT),
            allocation=sim.allocation(),
            fill=sim.source_fill("expire"),
            part=sim.open_part(),
            source_perp_equity=D(10000),
            source_leverages={"BTC": D(10)},
            market_prices=sim.PRICES,
            settings=sim.settings(),
            first_observed_at=now,
            source_account_state=sim.source_state(holds=True),
            risk_quotes=quotes,
        )
        await session.flush()
        row = await session.scalar(select(PaperCopyFill))
        assert row.skipped_reason == "paper_valuation_unavailable"
        trace = row.raw_payload["diagnostics"]
        assert trace["valuation"]["stage"] == "after_risk"
        assert trace["valuation"]["reason"] == "stale_mark"
        assert trace["partMs"]["risk"] >= 0
        assert "simulation" not in trace["partMs"]
