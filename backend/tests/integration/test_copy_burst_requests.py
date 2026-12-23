"""What a burst of source fills costs in exchange requests, with the real input readers."""

from collections import Counter
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from app.db.models import PaperCopyFill, PaperPosition
from app.services import paper_trading_service as paper
from app.services.copy_signal_service import SourceStateCache
from app.services.market_price_cache import MarketPriceCache

from .test_paper_copy_activation import (
    ACCOUNT,
    AFTER,
    SOURCE,
    NoFees,
    account,
    copy_market,  # noqa: F401
    replay_market,  # noqa: F401
    seed,
    settings,
    source_fill,
    stored_fill,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# The shared fixture replaces these readers. This module counts what they request.
READERS = {
    name: getattr(paper, name)
    for name in (
        "load_source_account_states",
        "load_execution_market_prices",
        "load_paper_order_books",
    )
}
FETCH_QUOTES = paper.QuoteCache.fetch


class CountingExchange:
    """A standard source long in BTC, counting every request by type."""

    def __init__(self) -> None:
        self.requests: Counter[str] = Counter()

    async def user_abstraction(self, *, user: str) -> str:
        self.requests["userAbstraction"] += 1
        return "default"

    async def meta(self, *, dex: str | None = None) -> dict[str, Any]:
        self.requests["meta"] += 1
        return {
            "collateralToken": 0,
            "universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 20}],
        }

    async def meta_and_asset_ctxs(self, *, dex: str | None = None, timing: Any = None) -> list[Any]:
        self.requests["metaAndAssetCtxs"] += 1
        return [
            {"collateralToken": 0, "universe": [{"name": "BTC", "maxLeverage": 20}]},
            [{"markPx": "100"}],
        ]

    async def clearinghouse_state(self, *, user: str, dex: str | None = None) -> dict[str, Any]:
        self.requests["clearinghouseState"] += 1
        leverage = {"type": "cross", "value": 10}
        return {
            "assetPositions": [{"position": {"coin": "BTC", "leverage": leverage, "szi": "100"}}],
            "marginSummary": {"accountValue": "10000"},
        }

    async def all_mids(self, *, dex: str | None = None) -> dict[str, str]:
        self.requests["allMids"] += 1
        return {"BTC": "100"}

    async def l2_book(self, *, coin: str) -> dict[str, Any]:
        self.requests["l2Book"] += 1
        return {
            "coin": coin,
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "levels": [[{"px": "99.99", "sz": "1000"}], [{"px": "100", "sz": "1000"}]],
        }


@pytest.fixture
def exchange(copy_market: None, monkeypatch: pytest.MonkeyPatch) -> CountingExchange:  # noqa: F811
    for name, reader in READERS.items():
        monkeypatch.setattr(paper, name, reader)
    monkeypatch.setattr(paper.QuoteCache, "fetch", FETCH_QUOTES)
    return CountingExchange()


def burst(count: int, *, first: int = 0) -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    return [
        source_fill(f"burst-{i:03}", at=now, start_position=str(i))
        for i in range(first, first + count)
    ]


async def seed_accounts(sessions: Any, count: int, *items: object) -> None:
    async with sessions() as session:
        await seed(session, *(account(key=f"trial_{i}") for i in range(1, count)), *items)


async def copy(
    sessions: Any,
    exchange: CountingExchange,
    fills: list[dict[str, Any]],
    cache: SourceStateCache | None = None,
) -> paper.CopyBatchResult:
    received = datetime.now(UTC)
    async with sessions() as session:
        return await paper.process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=fills,
            settings=settings(trading_copy_max_decision_age_seconds=20),
            client=exchange,  # type: ignore[arg-type]
            price_cache=MarketPriceCache(),
            source_state_cache=cache,
            first_observed_at_by_fill_id={fill["externalFillId"]: received for fill in fills},
            fee_schedule=NoFees(),  # type: ignore[arg-type]
        )


async def decisions(sessions: Any) -> list[PaperCopyFill]:
    async with sessions() as session:
        return list(await session.scalars(select(PaperCopyFill)))


async def test_a_burst_reads_the_account_mode_and_market_once(
    integration_sessionmaker: Any, exchange: CountingExchange
) -> None:
    await seed_accounts(integration_sessionmaker, 11)
    cache = SourceStateCache(max_age_seconds=15)

    # Three deliveries of two pages each.
    for first in (0, 12, 24):
        await copy(integration_sessionmaker, exchange, burst(12, first=first), cache)

    rows = await decisions(integration_sessionmaker)
    assert len(rows) == 36 * 11
    assert len({row.raw_payload["diagnostics"]["batch"]["id"] for row in rows}) == 6
    assert sum(row.action == "open" for row in rows) == 11
    assert exchange.requests["userAbstraction"] == 1
    assert exchange.requests["meta"] == 1
    # The book stays a fresh read for every page.
    assert exchange.requests["l2Book"] >= 6


async def test_fills_that_recovery_decided_first_cost_no_requests(
    integration_sessionmaker: Any,
    exchange: CountingExchange,
    replay_market: list[str],  # noqa: F811
) -> None:
    fills = [source_fill(f"old-{i:02}", at=AFTER, start_position=str(i)) for i in range(20)]
    await seed_accounts(integration_sessionmaker, 11, *(stored_fill(fill) for fill in fills))
    async with integration_sessionmaker() as session:
        await paper.process_paper_copy_recovery(
            session,
            source_wallet=SOURCE,
            settings=settings(),
            client=exchange,  # type: ignore[arg-type]
        )
    before = {row.id: row.skipped_reason for row in await decisions(integration_sessionmaker)}
    assert len(before) == 20 * 11
    assert set(before.values()) == {"recovery_entry_expired"}
    exchange.requests.clear()

    result = await copy(integration_sessionmaker, exchange, fills)

    assert not exchange.requests
    assert result == paper.CopyBatchResult()
    after = {row.id: row.skipped_reason for row in await decisions(integration_sessionmaker)}
    assert after == before


async def test_a_partly_decided_delivery_only_processes_the_rest(
    integration_sessionmaker: Any, exchange: CountingExchange
) -> None:
    await seed_accounts(integration_sessionmaker, 11)
    fills = burst(12)
    await copy(integration_sessionmaker, exchange, fills[:6])
    first = {row.id for row in await decisions(integration_sessionmaker)}
    exchange.requests.clear()

    await copy(integration_sessionmaker, exchange, fills)

    rows = await decisions(integration_sessionmaker)
    assert len(rows) == len({(row.account_key, row.source_fill_id) for row in rows}) == 12 * 11
    assert first <= {row.id for row in rows}
    # Six undecided fills fit one page.
    assert (
        len({r.raw_payload["diagnostics"]["batch"]["id"] for r in rows if r.id not in first}) == 1
    )
    assert exchange.requests["l2Book"] == 1


async def test_a_fill_is_processed_until_every_account_decided_it(
    integration_sessionmaker: Any, exchange: CountingExchange
) -> None:
    await seed_accounts(integration_sessionmaker, 2)
    fills = burst(1)
    await copy(integration_sessionmaker, exchange, fills)
    async with integration_sessionmaker() as session:
        for row in await session.scalars(
            select(PaperCopyFill).where(PaperCopyFill.account_key == ACCOUNT)
        ):
            await session.delete(row)
        for held in await session.scalars(
            select(PaperPosition).where(PaperPosition.account_key == ACCOUNT)
        ):
            await session.delete(held)
        await session.commit()
    exchange.requests.clear()

    await copy(integration_sessionmaker, exchange, fills)

    assert {row.account_key for row in await decisions(integration_sessionmaker)} == {
        ACCOUNT,
        "trial_1",
    }
    assert exchange.requests["l2Book"] == 1
