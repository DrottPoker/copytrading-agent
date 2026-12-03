"""Taker fees per perp market, as Hyperliquid charges HIP-3 deployer fees."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.services.market_fees import (
    VALIDATOR_MARKET_FEES,
    MarketFeeSchedule,
    MarketFeeTerms,
    market_fee_terms_from_meta,
    paper_fee_usd,
)

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("growth_mode", "scale", "multiplier"),
    [
        # The examples of Hyperliquid's HIP-3 deployer actions, as user fee units.
        (False, "0", "1"),
        (False, "0.5", "1.5"),
        (False, "1", "2"),
        (False, "3", "6"),
        (True, "0", "0.1"),
        (True, "0.5", "0.15"),
        (True, "1", "0.2"),
        (True, "3.01", "0.602"),
        (True, "9.99", "1.998"),
    ],
)
def test_the_multiplier_follows_the_deployer_fee_scale_and_growth_mode(
    growth_mode: bool,
    scale: str,
    multiplier: str,
) -> None:
    terms = MarketFeeTerms(deployer_fee_scale=Decimal(scale), growth_mode=growth_mode)

    assert terms.taker_fee_multiplier == Decimal(multiplier)


def test_a_validator_operated_perp_pays_the_base_rate() -> None:
    assert VALIDATOR_MARKET_FEES.taker_fee_multiplier == Decimal("1")


def test_terms_are_read_per_market_from_the_dex_meta() -> None:
    meta = {
        "universe": [
            {"name": "xyz:TSLA", "deployerFeeScale": "1.0", "growthMode": "enabled"},
            {"name": "xyz:GOLD", "deployerFeeScale": "1.0"},
            {"name": "xyz:NEW"},
            {"deployerFeeScale": "1.0"},
            "not a market",
        ]
    }

    terms = market_fee_terms_from_meta(meta)

    assert terms == {
        "xyz:TSLA": MarketFeeTerms(deployer_fee_scale=Decimal("1.0"), growth_mode=True),
        "xyz:GOLD": MarketFeeTerms(deployer_fee_scale=Decimal("1.0"), growth_mode=False),
        "xyz:NEW": VALIDATOR_MARKET_FEES,
    }
    assert market_fee_terms_from_meta({}) == {}
    assert market_fee_terms_from_meta(None) == {}


def test_a_paper_fee_scales_the_base_rate_by_its_market() -> None:
    settings = Settings(_env_file=None, paper_copy_fee_rate=Decimal("0.00045"))  # type: ignore[call-arg]
    terms = {"xyz:TSLA": MarketFeeTerms(deployer_fee_scale=Decimal("1"), growth_mode=True)}

    growth_fee = paper_fee_usd(Decimal("1000"), coin="xyz:TSLA", fee_terms=terms, settings=settings)
    base_fee = paper_fee_usd(Decimal("1000"), coin="BTC", fee_terms=terms, settings=settings)

    assert growth_fee == Decimal("0.09")
    assert base_fee == Decimal("0.45")


class MetaClient:
    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.calls: list[str | None] = []

    async def meta(self, *, dex: str | None = None) -> dict[str, Any]:
        self.calls.append(dex)
        reply = self.replies.get(dex or "")
        if isinstance(reply, Exception):
            raise reply
        return reply or {}


XYZ_META = {"universe": [{"name": "xyz:TSLA", "deployerFeeScale": "1.0", "growthMode": "enabled"}]}
GROWTH = MarketFeeTerms(deployer_fee_scale=Decimal("1.0"), growth_mode=True)


@pytest.mark.asyncio
async def test_the_schedule_reads_each_dex_once_until_it_is_due_again() -> None:
    client = MetaClient({"xyz": XYZ_META})
    schedule = MarketFeeSchedule(refresh=timedelta(hours=1))

    first = await schedule.terms_for(client, ["BTC", "xyz:TSLA"], now=NOW)  # type: ignore[arg-type]
    await schedule.terms_for(client, ["xyz:TSLA"], now=NOW + timedelta(minutes=59))  # type: ignore[arg-type]
    await schedule.terms_for(client, ["xyz:TSLA"], now=NOW + timedelta(hours=1))  # type: ignore[arg-type]

    # Validator-operated perps need no read; the HIP-3 dex is read again after an hour.
    assert first == {"BTC": VALIDATOR_MARKET_FEES, "xyz:TSLA": GROWTH}
    assert client.calls == ["xyz", "xyz"]


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_last_terms_and_waits_before_retrying() -> None:
    client = MetaClient({"xyz": XYZ_META})
    schedule = MarketFeeSchedule(refresh=timedelta(hours=1), retry=timedelta(minutes=1))
    await schedule.terms_for(client, ["xyz:TSLA"], now=NOW)  # type: ignore[arg-type]

    client.replies["xyz"] = RuntimeError("exchange unavailable")
    due = NOW + timedelta(hours=2)
    kept = await schedule.terms_for(client, ["xyz:TSLA"], now=due)  # type: ignore[arg-type]
    await schedule.terms_for(client, ["xyz:TSLA"], now=due + timedelta(seconds=30))  # type: ignore[arg-type]
    await schedule.terms_for(client, ["xyz:TSLA"], now=due + timedelta(minutes=1))  # type: ignore[arg-type]

    assert kept == {"xyz:TSLA": GROWTH}
    assert client.calls == ["xyz", "xyz", "xyz"]


@pytest.mark.asyncio
async def test_a_market_whose_dex_never_loaded_pays_the_base_rate() -> None:
    client = MetaClient({"xyz": RuntimeError("exchange unavailable")})
    schedule = MarketFeeSchedule()

    terms = await schedule.terms_for(client, ["xyz:TSLA", "flx:OIL"], now=NOW)  # type: ignore[arg-type]

    assert terms == {"xyz:TSLA": VALIDATOR_MARKET_FEES, "flx:OIL": VALIDATOR_MARKET_FEES}
    assert sorted(call or "" for call in client.calls) == ["flx", "xyz"]
