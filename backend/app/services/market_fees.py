"""Taker fee of each perp market, relative to the account's base taker rate.

Validator-operated perps charge the base rate. The deployer of a HIP-3 market
sets a fee scale for it, and the user pays a protocol share of
``max(1, scale)`` and a deployer share of ``scale``, both in units of the base
fee. Growth mode cuts the whole fee by 90%. The exchange lists the scale
(``deployerFeeScale``) and growth mode (``growthMode``) per market in the
``meta`` of each perp dex; a scale changes at most once per 30 days.
"""

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.core.config import Settings
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.market_price_cache import decimal_or_none, dex_from_coin

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
ONE = Decimal("1")
GROWTH_MODE_FEE_FACTOR = Decimal("0.1")
MARKET_FEE_REFRESH = timedelta(hours=1)
# A dex whose terms could not be read is retried after this long, not on every fill.
MARKET_FEE_RETRY = timedelta(minutes=1)


@dataclass(frozen=True)
class MarketFeeTerms:
    """Fee settings of one perp market; the defaults describe a validator-operated perp."""

    deployer_fee_scale: Decimal = ZERO
    growth_mode: bool = False

    @property
    def taker_fee_multiplier(self) -> Decimal:
        """The market's all-in taker fee as a multiple of the base taker rate."""

        scale = max(self.deployer_fee_scale, ZERO)
        multiplier = max(ONE, scale) + scale
        return multiplier * GROWTH_MODE_FEE_FACTOR if self.growth_mode else multiplier


VALIDATOR_MARKET_FEES = MarketFeeTerms()


def market_fee_terms_from_meta(meta: Any) -> dict[str, MarketFeeTerms]:
    """Fee terms per market name from one perp dex's ``meta`` reply."""

    universe = meta.get("universe") if isinstance(meta, dict) else None
    if not isinstance(universe, list):
        return {}
    terms: dict[str, MarketFeeTerms] = {}
    for asset in universe:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if not isinstance(name, str) or not name:
            continue
        terms[name] = MarketFeeTerms(
            deployer_fee_scale=decimal_or_none(asset.get("deployerFeeScale")) or ZERO,
            growth_mode=asset.get("growthMode") == "enabled",
        )
    return terms


def paper_fee_usd(
    notional_usd: Decimal,
    *,
    coin: str,
    fee_terms: Mapping[str, MarketFeeTerms],
    settings: Settings,
) -> Decimal:
    """Taker fee of a paper fill: the base rate scaled by its market's fee terms."""

    terms = fee_terms.get(coin, VALIDATOR_MARKET_FEES)
    return notional_usd * settings.paper_copy_fee_rate * terms.taker_fee_multiplier


class MarketFeeSchedule:
    """Fee terms of the markets paper trades in, read from the exchange per perp dex.

    Each dex is read again after ``refresh``. A failed read keeps the terms it had
    and is retried after ``retry``. A HIP-3 market whose dex was never read pays
    the base rate, and the miss is logged.
    """

    def __init__(
        self,
        *,
        refresh: timedelta = MARKET_FEE_REFRESH,
        retry: timedelta = MARKET_FEE_RETRY,
    ) -> None:
        self._refresh = refresh
        self._retry = retry
        self._terms: dict[str, dict[str, MarketFeeTerms]] = {}
        self._loaded_at: dict[str, datetime] = {}
        self._attempted_at: dict[str, datetime] = {}
        self._lock = asyncio.Lock()

    async def terms_for(
        self,
        client: HyperliquidClient,
        coins: Iterable[str],
        *,
        now: datetime | None = None,
    ) -> dict[str, MarketFeeTerms]:
        resolved_now = now or datetime.now(UTC)
        wanted = {str(coin or "").strip() for coin in coins}
        wanted.discard("")
        dexes = {dex_from_coin(coin) for coin in wanted}
        dexes.discard("")
        async with self._lock:
            for dex in sorted(dexes):
                if self._is_current(dex, now=resolved_now):
                    continue
                self._attempted_at[dex] = resolved_now
                try:
                    terms = market_fee_terms_from_meta(await client.meta(dex=dex))
                except Exception as exc:
                    logger.warning("market fee terms fetch failed dex=%s error=%s", dex, exc)
                    continue
                if not terms:
                    logger.warning("market fee terms missing from meta dex=%s", dex)
                    continue
                self._terms[dex] = terms
                self._loaded_at[dex] = resolved_now

            result: dict[str, MarketFeeTerms] = {}
            for coin in wanted:
                dex = dex_from_coin(coin)
                terms_for_coin = self._terms.get(dex, {}).get(coin) if dex else None
                if dex and terms_for_coin is None:
                    logger.warning("market fee terms unavailable coin=%s; base rate applies", coin)
                result[coin] = terms_for_coin or VALIDATOR_MARKET_FEES
            return result

    def _is_current(self, dex: str, *, now: datetime) -> bool:
        loaded_at = self._loaded_at.get(dex)
        if loaded_at is not None and now - loaded_at < self._refresh:
            return True
        attempted_at = self._attempted_at.get(dex)
        return attempted_at is not None and now - attempted_at < self._retry


# One schedule per process, shared by every paper path that charges a fee.
MARKET_FEE_SCHEDULE = MarketFeeSchedule()


async def load_market_fee_terms(
    coins: Iterable[str],
    *,
    settings: Settings,
    schedule: MarketFeeSchedule | None = None,
) -> dict[str, MarketFeeTerms]:
    """Fee terms of the HIP-3 markets among ``coins``, read with a client of its own.

    Validator-operated perps need no read: a coin missing from the result pays
    the base rate, as in ``paper_fee_usd``.
    """

    hip3_coins = {coin for coin in coins if dex_from_coin(coin)}
    if not hip3_coins:
        return {}
    async with HyperliquidClient(settings) as client:
        return await (schedule or MARKET_FEE_SCHEDULE).terms_for(client, hip3_coins)
