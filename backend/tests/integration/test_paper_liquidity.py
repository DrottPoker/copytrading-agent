"""Exercise paper execution across committed transactions and worker restarts."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    PaperAccountEquitySnapshot,
    PaperBookDepth,
    PaperCopyFill,
    PaperPosition,
    PaperTradingAccount,
)
from app.services import paper_trading_service as paper
from app.services.copy_types import CopyBatchResult
from app.services.paper_execution_simulator import OrderBook, parse_order_book
from app.services.paper_recovery import pending_exits, recovery_health
from app.workers.monitor_worker import CopyRecoveryRequests, run_copy_recovery_schedule

from . import test_paper_simulation as sim
from .test_paper_copy_activation import (
    ACCOUNT,
    AFTER,
    SOURCE,
    STARTED_AT,
    NoFees,
    account,
    copy_market,  # noqa: F401
    position,
    replay,
    replay_market,  # noqa: F401
    seed,
    settings,
    source_fill,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
type Sessions = async_sessionmaker[AsyncSession]


class Books:
    def __init__(self) -> None:
        self.time = int(datetime.now(UTC).timestamp() * 1000) - 100
        self.quantity = "0.6"
        self.calls = 0
        self.missing = False

    async def all_mids(self) -> dict[str, str]:
        return {"BTC": "100"}

    async def l2_book(self, *, coin: str) -> dict[str, Any]:
        self.calls += 1
        if self.missing:
            return {}
        return {
            "coin": coin,
            "time": self.time,
            "levels": [[{"px": "99.9", "sz": self.quantity}], [{"px": "100.1", "sz": "10"}]],
        }

    async def load(self, *_: object, **__: object) -> dict[str, OrderBook]:
        book = parse_order_book(await self.l2_book(coin="BTC"))
        return {"BTC": book} if book else {}


@pytest.fixture
def books(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Books:
    request.getfixturevalue("replay_market")
    market = Books()
    monkeypatch.setattr(paper, "load_paper_order_books", market.load)
    return market


async def process(session: AsyncSession, *fills: dict[str, Any]) -> CopyBatchResult:
    return await paper.process_paper_copy_fills(
        session,
        source_wallet=SOURCE,
        fills=list(fills),
        first_observed_at_by_fill_id={item["externalFillId"]: AFTER for item in fills},
        settings=settings(
            trading_copy_max_entry_age_seconds=0, paper_copy_fee_rate=Decimal("0.01")
        ),
        client=object(),
        fee_schedule=NoFees(),
    )  # type: ignore[arg-type]


def reduction(key: str, start: str = "2") -> dict[str, Any]:
    return source_fill(key, at=AFTER, direction="Close Long", start_position=start)


async def test_six_orders_share_depth_per_account_across_restarts(
    integration_sessionmaker: Sessions, books: Books
) -> None:
    orders = [reduction(str(i), str(6 - i)) for i in range(6)]
    async with integration_sessionmaker() as session:
        await seed(session)
        session.add(account(key="experiment", label="Experiment"))
        await session.flush()
        for key in [ACCOUNT, "experiment"]:
            held = position(opened_at=STARTED_AT)
            held.account_key = key
            held.size = Decimal("6")
            held.margin_usd = Decimal("60")
            held.notional_usd = Decimal("600")
            session.add(held)
        await session.commit()
        await process(session, *orders)
    async with integration_sessionmaker() as session:
        await process(session, *orders)
        await replay(session)
        rows = list(
            await session.scalars(select(PaperCopyFill).where(PaperCopyFill.action != "skip"))
        )
        assert sorted(row.account_key for row in rows) == sorted([ACCOUNT, "experiment"])
        traces = [row.raw_payload["diagnostics"] for row in rows]
        assert traces[0]["signalId"] == traces[1]["signalId"] == paper.signal_id(SOURCE, "0")
        assert traces[0]["batch"]["id"] == traces[1]["batch"]["id"]
        for trace in traces:
            assert trace["engineVersion"] == paper.COPY_ENGINE_VERSION
            assert trace["batch"]["size"] == 6
            assert trace["batch"]["stagesMs"]["booksAndLocks"] >= 0
            assert trace["accountScopeMs"] >= 0
            assert trace["batchElapsedAtPartMs"] >= 0
            assert trace["partMs"]["simulation"] >= 0
            assert trace["valuation"] is None
        for row in rows:
            assert row.action == "reduce" and row.size == Decimal("0.6")
            assert row.price == Decimal("99.9") and row.fee_usd == Decimal("0.5994")
            receipt = row.raw_payload["paper"]["orderBookFill"]
            assert Decimal(receipt["requestedSize"]) == Decimal(receipt["acceptedSize"]) == 1
            assert (
                Decimal(receipt["canceledSize"])
                == Decimal(receipt["residualSize"])
                == Decimal("0.4")
            )
            assert receipt["depleted"] and receipt["exchangeTimeMs"] == books.time
            assert Decimal(row.raw_payload["tradeIntent"]["limitPrice"]) == Decimal("99.8")
        assert list(await session.scalars(select(PaperPosition.size))) == [Decimal("5.4")] * 2
        health = await recovery_health(session)
        assert health.depleted_orders >= 12 and health.pending_exits == 12


async def test_recovery_waits_for_new_depth_and_finishes_before_the_exit_warning(
    integration_sessionmaker: Sessions,
    books: Books,
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=STARTED_AT))
        assert (await process(session, reduction("fast-exit", "1"))).pending_closes == 1

    requests = CopyRecoveryRequests(capacity=256)
    stop = asyncio.Event()
    attempts = []

    async def recover(source: str | None) -> CopyBatchResult:
        assert source == SOURCE
        if attempts:
            books.time = int(datetime.now(UTC).timestamp() * 1000)
        async with integration_sessionmaker() as session:
            result = await replay(session)
            attempts.append(result.pending_closes)
            if not result.pending_closes:
                stop.set()
            return result

    requests.request([SOURCE])
    await asyncio.wait_for(
        run_copy_recovery_schedule(
            recover=recover,
            stop_event=stop,
            interval_seconds=15,
            recovery_requests=requests,
            retry_pending_exits=True,
        ),
        timeout=10,
    )
    assert attempts == [1, 0]
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperPosition)) is None
        assert await pending_exits(session, SOURCE, 25) == ([], {})
        assert sorted(await session.scalars(select(PaperCopyFill.size))) == [
            Decimal("0.4"),
            Decimal("0.6"),
        ]


async def test_only_the_unfilled_part_of_a_reduction_is_retried(
    integration_sessionmaker: Sessions, books: Books
) -> None:
    held = position(opened_at=STARTED_AT)
    held.size = Decimal("2")
    order = reduction("half")
    async with integration_sessionmaker() as session:
        await seed(session, held)
        assert (await process(session, order)).pending_closes == 1
        assert await session.scalar(select(PaperCopyFill.retry_size)) == Decimal("0.4")
    async with integration_sessionmaker() as session:
        books.time += 1
        assert (await process(session, order)).pending_closes == 0
        assert await session.scalar(select(PaperPosition.size)) == Decimal("1.4")
        await replay(session)
        await replay(session)
        assert await session.scalar(select(PaperPosition.size)) == 1
        assert sorted(await session.scalars(select(PaperCopyFill.size))) == [
            Decimal("0.4"),
            Decimal("0.6"),
        ]
        payloads = list(await session.scalars(select(PaperCopyFill.raw_payload)))
        assert {p["diagnostics"]["signalId"] for p in payloads} == {paper.signal_id(SOURCE, "half")}
        assert await pending_exits(session, SOURCE, 25) == ([], {})


async def test_missing_stale_and_out_of_order_books_cannot_fill(
    integration_sessionmaker: Sessions, books: Books
) -> None:
    async with integration_sessionmaker() as session:
        held = position(opened_at=STARTED_AT)
        await seed(session, held)
        books.missing = True
        await process(session, reduction("missing", "1"))
        row = await session.scalar(select(PaperCopyFill))
        assert row and row.skipped_reason == "paper_book_unavailable"
        assert row.raw_payload["paper"]["orderBookFill"]["acceptedSize"] == "0"
        assert (await recovery_health(session)).unpriced_books == 1
        books.missing = False
        stamp = books.time
        books.time -= 60000
        await replay(session)
        assert books.calls == 3
        assert await session.scalar(select(PaperPosition.size)) == 1
        books.time = stamp
        await replay(session)
        health = await recovery_health(session)
        assert health.unpriced_books == 0 and health.unpriced_ms > 0
        books.time -= 1
        await replay(session)
        assert await session.scalar(select(PaperPosition.size)) == Decimal("0.4")
        books.time = stamp + 1
        await replay(session)
        assert await session.scalar(select(PaperPosition)) is None


async def test_missing_entry_book_records_an_unavailable_decision(
    integration_sessionmaker: Sessions, books: Books
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session)
        books.missing = True
        await process(session, source_fill("entry", at=AFTER))
        assert await session.scalar(select(PaperPosition)) is None
        row = await session.scalar(select(PaperCopyFill))
        assert row and row.skipped_reason == "paper_book_unavailable"
        assert row.raw_payload["paper"]["orderBookFill"]["unavailable"]


async def test_even_a_small_remainder_keeps_the_exit_open(
    integration_sessionmaker: Sessions,
    books: Books,
) -> None:
    books.quantity = "0.999999999"
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=STARTED_AT))
        await process(session, reduction("dust", "1"))
        assert await session.scalar(select(PaperPosition.size)) == Decimal("0.000000001")
        assert await session.scalar(select(PaperCopyFill.action)) == "reduce"
        books.time += 1
        await replay(session)
        assert await session.scalar(select(PaperPosition)) is None
        assert sorted(await session.scalars(select(PaperCopyFill.action))) == ["close", "reduce"]


async def test_rolling_back_a_partial_close_restores_its_depth_and_inventory(
    integration_sessionmaker: Sessions,
    books: Books,
) -> None:
    async with integration_sessionmaker() as session:
        held = position(opened_at=STARTED_AT)
        await seed(session, held)
        key = held.id
        result = await paper.close_paper_position_manually(
            session, position_id=key, settings=settings(), client=books
        )  # type: ignore[arg-type]
        assert result.pending_closes == 1
        await session.flush()
        await session.rollback()
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperBookDepth)) is None
        assert await session.scalar(select(PaperCopyFill)) is None
        assert await session.scalar(select(PaperPosition.size)) == 1
        await process(session, reduction("retry", "1"))
        assert await session.scalar(select(PaperPosition.size)) == Decimal("0.4")


async def test_partial_flip_stays_open_until_flat(
    integration_sessionmaker: Sessions, books: Books
) -> None:
    flip = source_fill("flip", at=AFTER, direction="Long > Short", start_position="1")
    flip["size"] = "2"
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=STARTED_AT))
        await process(session, flip)
        rows = list(
            await session.scalars(select(PaperCopyFill).order_by(PaperCopyFill.sequence_index))
        )
        assert [row.action for row in rows] == ["reduce", "skip"]
        assert rows[1].skipped_reason == "flip_close_pending"
        books.time += 1
        await replay(session)
        assert await session.scalar(select(PaperPosition)) is None
        assert sorted(await session.scalars(select(PaperCopyFill.action))) == [
            "flip_close",
            "reduce",
            "skip",
        ]


async def test_two_sources_racing_for_one_account_cannot_spend_the_same_bids(
    integration_sessionmaker: Sessions,
) -> None:
    market = Books()
    async with integration_sessionmaker() as session:
        await sim.seed_two_sources(session, second_coin="BTC")
        ids = list(await session.scalars(select(PaperPosition.id)))

    async def close(key: UUID) -> int:
        async with integration_sessionmaker() as session:
            result = await paper.close_paper_position_manually(
                session, position_id=key, settings=settings(), client=market
            )  # type: ignore[arg-type]
            await session.commit()
            assert result.pending_closes == 1
            return result.processed_fills

    async with asyncio.timeout(10):
        assert sum(await asyncio.gather(*(close(key) for key in ids))) == 1
    async with integration_sessionmaker() as session:
        assert sorted(await session.scalars(select(PaperPosition.size))) == [
            Decimal("0.4"),
            Decimal("1"),
        ]
        assert (await recovery_health(session)).pending_exits == 2


async def test_manual_close_retries_the_remaining_position(
    integration_sessionmaker: Sessions, books: Books
) -> None:
    async with integration_sessionmaker() as session:
        held = position(opened_at=STARTED_AT)
        await seed(session, held)
        outcome = await paper.close_paper_position_manually(
            session, position_id=held.id, settings=settings(), client=books
        )  # type: ignore[arg-type]
        await session.commit()
        assert outcome.pending_closes == 1
        assert (await recovery_health(session)).pending_exits == 1
        assert held.size == Decimal("0.4")
    async with integration_sessionmaker() as session:
        books.time += 1
        await paper.process_paper_copy_recovery(
            session, source_wallet=SOURCE, settings=settings(), client=books
        )  # type: ignore[arg-type]
        assert await session.scalar(select(PaperPosition)) is None
        rows = list(
            await session.scalars(select(PaperCopyFill).order_by(PaperCopyFill.sequence_index))
        )
        assert [row.action for row in rows] == ["reduce", "close"]
        assert [row.size for row in rows] == [Decimal("0.6"), Decimal("0.4")]


async def test_hard_stop_survives_no_book_rebound_and_manual_intervention(
    integration_sessionmaker: Sessions,
) -> None:
    config = sim.settings(
        paper_copy_order_book_fills=True, live_trading_hard_stop_drawdown_pct=Decimal("0.35")
    )
    client = Books()
    client.missing = True
    async with integration_sessionmaker() as session:
        held = sim.position()
        await sim.seed(session, held, *sim.drawdown_snapshots(latest="640"))

    async def stop() -> int:
        return await paper.run_paper_hard_stops(
            integration_sessionmaker, client=client, settings=config, now=sim.NOW
        )  # type: ignore[arg-type]

    assert await stop() == 1
    async with integration_sessionmaker() as session:
        session.add(
            PaperAccountEquitySnapshot(
                account_key=sim.ACCOUNT,
                equity_usd=Decimal("1100"),
                recorded_at=sim.NOW - timedelta(seconds=1),
            )
        )
        await session.commit()
        with pytest.raises(paper.PaperAccountControlError, match="Hard stop"):
            await paper.set_paper_trading_account_enabled(
                session, account_key=sim.ACCOUNT, enabled=True, settings=config
            )
        await session.rollback()
    client.missing = False
    assert await stop() == 1
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperPosition.size)) == Decimal("0.4")
        result = await paper.close_paper_position_manually(
            session, position_id=held.id, settings=config, client=client
        )  # type: ignore[arg-type]
        await session.commit()
        assert result.pending_closes == 1 and result.processed_fills == 0
    client.time += 1
    config = config.model_copy(update={"paper_copy_loss_limits_enabled": False})
    assert await stop() == 1
    assert await stop() == 0
    async with integration_sessionmaker() as session:
        saved = await session.get(PaperTradingAccount, sim.ACCOUNT)
        assert saved and not saved.enabled and saved.exit_only_reason == "hard_stop_drawdown"
        assert await session.scalar(select(PaperPosition)) is None
        assert await session.scalar(select(PaperBookDepth.exchange_ms)) == client.time
