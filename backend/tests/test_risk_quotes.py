import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.services.paper_execution_simulator import (
    cross_liquidation_due,
    isolated_liquidation_due,
    maintenance_margin_usd,
)
from app.services.risk_quotes import QuoteCache, margin_tiers, parse_contexts

from .test_paper_execution_simulator import position

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["absent", "missing_mark"])
async def test_missing_btc_refreshes_once_for_concurrent_requests(initial):
    class Client:
        calls = 0

        async def meta_and_asset_ctxs(self, *, dex, timing=None):
            assert dex is None
            self.calls += 1
            await asyncio.sleep(0)
            assets = [{"name": "ETH"}]
            quotes = [{"markPx": "10"}]
            if self.calls > 1 or initial == "missing_mark":
                assets.append({"name": "BTC"})
                quotes.append({"markPx": "100" if self.calls > 1 else None})
            return [{"universe": assets}, quotes]

    cache, client = QuoteCache(), Client()
    await cache.fetch(client, {"ETH"}, 10)
    results = await asyncio.gather(*(cache.fetch(client, {"BTC"}, 10) for _ in range(7)))
    assert client.calls == 2
    assert all(result["BTC"].mark == 100 for result in results)


async def test_concurrent_quote_failures_share_one_request_and_allow_an_immediate_retry():
    class Client:
        calls = 0

        async def meta_and_asset_ctxs(self, *, dex, timing=None):
            self.calls += 1
            await asyncio.sleep(0)
            if self.calls == 2:
                raise TimeoutError
            return [
                {"universe": [{"name": "ETH"}, {"name": "BTC"}]},
                [{"markPx": "10"}, {"markPx": "100" if self.calls > 2 else None}],
            ]

    cache, client = QuoteCache(), Client()
    await cache.fetch(client, {"ETH"}, 10)
    failures = await asyncio.gather(*(cache.fetch(client, {"BTC"}, 10) for _ in range(7)))
    assert failures == [{}] * 7 and client.calls == 2
    assert (await cache.fetch(client, {"ETH"}, 10))["ETH"].mark == 10
    assert client.calls == 2
    assert (await cache.fetch(client, {"BTC"}, 10))["BTC"].mark == 100
    assert client.calls == 3


def test_dex_identity_and_independent_prices():
    meta = {"collateralToken": 0, "universe": [{"name": "xyz:A", "maxLeverage": 20}]}
    ctx = {"midPx": "105", "markPx": "NaN", "oraclePx": "104", "funding": "-0.01"}

    def parse(dex, requested=NOW):
        return parse_contexts(
            [meta, [ctx]], dex=dex, dex_index=2, received_at=NOW, requested_at=requested
        )

    assert not parse("")
    q = parse("xyz")["xyz:A"]
    assert q.asset_id == 120000 and q.collateral_token == 0 and q.source_at is None
    assert q.mid == 105 and q.mark is None and q.oracle == 104 and q.funding_rate == D("-0.01")
    assert q.fresh(NOW, 2)
    assert not parse("xyz", NOW - timedelta(seconds=3))["xyz:A"].fresh(NOW, 2)
    ctx["time"] = int((NOW - timedelta(seconds=5)).timestamp() * 1000)
    assert not parse("xyz")["xyz:A"].fresh(NOW, 2)
    ctx["coin"] = "xyz:B"
    assert not parse("xyz")


def test_maintenance_tiers_are_continuous_and_cross_uses_combined_size():
    asset = {"marginTableId": 55, "maxLeverage": 20}
    assert not margin_tiers(asset, {})
    tiers = margin_tiers(
        asset,
        {
            55: {
                "marginTiers": [
                    {"lowerBound": "0", "maxLeverage": 20},
                    {"lowerBound": "100", "maxLeverage": 10},
                ]
            }
        },
    )
    assert len(tiers) == 2
    p = position(tiers=tiers, margin_usd=D("2.5"))
    for mark, margin in [(99, "2.475"), (100, "2.5"), (101, "2.55")]:
        assert maintenance_margin_usd(p, mark_price=D(mark)) == D(margin)
    assert isolated_liquidation_due(p, mark_price=D(100))
    cross = position(tiers=tiers, margin_mode="cross")
    for cash, due in [("7.5", True), ("7.51", False)]:
        assert (
            cross_liquidation_due(
                [cross, cross], cash_balance_usd=D(cash), mark_prices={"BTC": D(100)}
            )
            is due
        )
