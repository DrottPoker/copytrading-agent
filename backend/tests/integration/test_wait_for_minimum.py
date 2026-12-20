"""Persist only consecutive, verified opening quantities until they reach minimum size."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.db.models import PaperCopyFill, PaperPosition, PaperTradingAccount, WalletFill
from app.services.copy_signal_service import ExecutionMarketPrices
from app.services.paper_experiments import PaperExperimentRules
from app.services.paper_trading_service import apply_paper_fill_part

from . import test_paper_simulation as sim
from .test_paper_experiments import EXPERIMENT, add_part, seed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def send(
    factory,
    name,
    start,
    size,
    *,
    price="100",
    mode="default",
    close=False,
    account_key=EXPERIMENT,
    timestamp=None,
):
    async with factory() as session:
        account = await session.get(PaperTradingAccount, account_key, with_for_update=True)
        fill = {**sim.source_fill(name, timestamp=timestamp), "price": price, "size": size}
        part = sim.close_part("1") if close else add_part(held_before=start, size=size)
        state = replace(
            sim.source_state(holds=True),
            account_mode=mode,
            collateral_token=0,
            size_decimals={"BTC": 3},
        )
        result = await apply_paper_fill_part(
            session,
            account=account,
            allocation=sim.allocation(),
            fill=fill,
            part=part,
            source_account_state=state,
            source_perp_equity=D(10000),
            source_leverages={"BTC": D(10)},
            settings=sim.settings(live_trading_min_order_notional_buffer_usd=D("0.1")),
            market_prices=ExecutionMarketPrices(prices={"BTC": D(price)}, sources={"BTC": "test"}),
            first_observed_at=datetime.now(UTC),
        )
        await session.commit()
        return result


async def setup_accounts(factory):
    async with factory() as session:
        await seed(session, rules=PaperExperimentRules(wait_for_minimum=True), copied=True)
    first = await send(factory, "start", "0", "2")
    assert first.skip_reasons == {"waiting_for_minimum": 1}


@pytest.mark.parametrize("size", ["1", "8"])
async def test_known_source_close_cancels_pending_even_if_add_crosses_minimum(
    integration_sessionmaker, size
):
    await setup_accounts(integration_sessionmaker)
    stamp = datetime.now(UTC)
    async with integration_sessionmaker.begin() as writer:
        for key, offset, held, quantity, direction in [
            ("next", 0, "2", size, "Open Long"),
            ("end", 1, str(2 + int(size)), str(2 + int(size)), "Close Long"),
            ("reopen", 2, "0", "10", "Open Long"),
        ]:
            writer.add(
                WalletFill(
                    wallet_address=sim.SOURCE,
                    external_fill_id=key,
                    coin="BTC",
                    price=D(100),
                    size=D(quantity),
                    side="sell" if key == "end" else "buy",
                    timestamp_ms=int(stamp.timestamp() * 1000) + offset,
                    raw_json={"dir": direction, "startPosition": held},
                )
            )
    result = await send(integration_sessionmaker, "next", "2", size, timestamp=stamp)
    assert result.skip_reasons == {"source_position_already_closed": 1}
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperPosition)) is None
        assert not any(await session.scalars(select(PaperCopyFill.pending_entry_until)))


async def test_pending_survives_restart_duplicate_and_buffered_minimum(integration_sessionmaker):
    factory = integration_sessionmaker
    await setup_accounts(factory)
    assert (await send(factory, "start", "0", "2")).processed_fills == 0
    assert (await send(factory, "next", "2", "3")).skip_reasons == {"waiting_for_minimum": 1}
    assert (await send(factory, "cross", "5", "1")).processed_fills == 1
    assert (await send(factory, "control", "0", "2", account_key=sim.ACCOUNT)).processed_fills == 1
    async with factory() as session:
        assert (
            await session.scalar(
                select(PaperCopyFill).where(PaperCopyFill.pending_entry_until.is_not(None))
            )
            is None
        )
        rows = {item.source_fill_id: item for item in await session.scalars(select(PaperCopyFill))}
        assert (
            rows["start"].raw_payload["pendingEntry"]["expiresAt"]
            == rows["next"].raw_payload["pendingEntry"]["expiresAt"]
        )
        assert rows["cross"].size == D("0.12")
        assert rows["cross"].raw_payload["paper"]["experimentRule"] == "wait_for_minimum"
        assert rows["control"].notional_usd == D("10.10")
        audit = rows["control"].raw_payload["tradeIntent"]["sizing"]
        assert D(audit["executedExcessUsd"]) == D("6.1")
        assert D(audit["executedMarginFraction"]) == D("0.00101")


@pytest.mark.parametrize("event", ["mode", "reduction", "expired", "drift", "gap", "restart"])
async def test_pending_cannot_join_a_broken_lifecycle(integration_sessionmaker, event):
    factory = integration_sessionmaker
    await setup_accounts(factory)
    if event == "reduction":
        await send(factory, "reduce", "2", "1", close=True)
    if event in {"expired", "restart"}:
        async with factory() as session:
            if event == "expired":
                row = await session.scalar(select(PaperCopyFill))
                row.pending_entry_until = datetime.now(UTC) - timedelta(seconds=1)
            else:
                account = await session.get(PaperTradingAccount, EXPERIMENT)
                account.copy_started_at = datetime.now(UTC)
            await session.commit()
    result = await send(
        factory,
        "continuation",
        "3" if event == "gap" else "2",
        "8",
        price="105" if event == "drift" else "100",
        mode="unifiedAccount" if event == "mode" else "default",
    )
    assert result.processed_fills == 0
    assert (await send(factory, "later", "10", "4")).processed_fills == 0
    async with factory() as session:
        assert await session.scalar(select(PaperPosition)) is None
        assert (
            await session.scalar(
                select(PaperCopyFill).where(PaperCopyFill.pending_entry_until.is_not(None))
            )
            is None
        )
