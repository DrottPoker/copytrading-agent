import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.db.models import TradingAccount
from app.integrations import hyperliquid_live_client
from app.integrations.hyperliquid_live_client import (
    HyperliquidLiveOrderRejectedError,
    HyperliquidLiveTradingClient,
    HyperliquidLiveTradingConfigurationError,
    live_order_wire_price,
    live_order_wire_values,
    parse_order_response,
)
from app.services.trading_core import MarginMode, TradeIntent


class FakeExchange:
    def __init__(
        self,
        *,
        info: object | None = None,
        leverage_update_response: dict[str, object] | None = None,
    ) -> None:
        if info is not None:
            self.info = info
        self.orders: list[dict[str, object]] = []
        self.leverage_updates: list[dict[str, object]] = []
        self.events: list[str] = []
        self.leverage_update_response = (
            leverage_update_response
            if leverage_update_response is not None
            else {"status": "ok", "response": {"type": "default"}}
        )

    def update_leverage(
        self,
        leverage: int,
        coin: str,
        is_cross: bool = True,
    ) -> dict[str, object]:
        self.events.append("update_leverage")
        self.leverage_updates.append(
            {
                "coin": coin,
                "leverage": leverage,
                "is_cross": is_cross,
            }
        )
        return self.leverage_update_response

    def order(
        self,
        coin: str,
        is_buy: bool,
        size: float,
        limit_price: float,
        order_type: dict[str, object],
        *,
        reduce_only: bool,
        cloid: object,
    ) -> dict[str, object]:
        self.events.append("order")
        self.orders.append(
            {
                "coin": coin,
                "is_buy": is_buy,
                "size": size,
                "limit_price": limit_price,
                "order_type": order_type,
                "reduce_only": reduce_only,
                "cloid": cloid,
            }
        )
        return {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {
                            "filled": {
                                "oid": 123,
                                "totalSz": str(size),
                                "avgPx": str(limit_price),
                            }
                        }
                    ]
                },
            },
        }


class KeyErrorExchange(FakeExchange):
    def order(
        self,
        coin: str,
        is_buy: bool,
        size: float,
        limit_price: float,
        order_type: dict[str, object],
        *,
        reduce_only: bool,
        cloid: object,
    ) -> dict[str, object]:
        raise KeyError(coin)


class FakeInfo:
    def __init__(
        self,
        *,
        assets: dict[str, int],
        size_decimals: dict[int, int],
    ) -> None:
        self.assets = assets
        self.asset_to_sz_decimals = size_decimals

    def name_to_asset(self, coin: str) -> int:
        return self.assets[coin]


def test_parse_order_response_filled() -> None:
    result = parse_order_response(
        {
            "status": "ok",
            "response": {
                "data": {
                    "statuses": [
                        {
                            "filled": {
                                "oid": 99,
                                "totalSz": "1.2",
                                "avgPx": "10.5",
                            }
                        }
                    ]
                }
            },
        },
        client_order_id="0xabc",
    )

    assert result.status == "filled"
    assert result.exchange_order_id == "99"
    assert result.filled_size == Decimal("1.2")
    assert result.average_fill_price == Decimal("10.5")


def test_live_client_blocks_when_live_disabled() -> None:
    settings = Settings()
    settings.live_trading_enabled = False
    client = HyperliquidLiveTradingClient(settings=settings)

    with pytest.raises(HyperliquidLiveTradingConfigurationError):
        client.validate_live_configuration()


@pytest.mark.parametrize("coin", ["BTC", "ETH", "@107", "xyz:FOO"])
def test_live_entry_market_policy_allows_every_coin(coin: str) -> None:
    settings = mainnet_live_test_settings()
    client = HyperliquidLiveTradingClient(settings=settings)
    client.validate_entry_guardrails(live_test_intent(coin=coin))


def test_live_client_accepts_source_leverage_without_local_cap() -> None:
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(settings=settings)

    client.validate_account_order(
        account=live_test_account(status="enabled"),
        intent=live_test_intent(leverage=Decimal("25")),
    )


@pytest.mark.asyncio
async def test_live_client_rejects_fractional_entry_leverage() -> None:
    exchange = FakeExchange()
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )

    with pytest.raises(
        HyperliquidLiveTradingConfigurationError,
        match="whole number",
    ):
        await client.submit_order(
            account=live_test_account(status="enabled"),
            intent=live_test_intent(leverage=Decimal("2.5")),
        )

    assert exchange.leverage_updates == []
    assert exchange.orders == []


@pytest.mark.asyncio
async def test_live_client_submits_ioc_order_with_fake_exchange() -> None:
    exchange = FakeExchange()
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = TradingAccount(
        key="live_test",
        account_type="live",
        label="Live Test",
        status="enabled",
        network="testnet",
        wallet_address="0x" + "2" * 40,
    )
    intent = TradeIntent(
        account_key="live_test",
        account_type="live",
        source_wallet="0xsource",
        source_fill_id="fill-1",
        sequence_index=0,
        client_order_id="0x" + "a" * 32,
        coin="BTC",
        action="open",
        side="long",
        is_buy=True,
        reduce_only=False,
        size=Decimal("0.5"),
        notional_usd=Decimal("50"),
        margin_usd=Decimal("10"),
        leverage=Decimal("5"),
        limit_price=Decimal("100.25"),
        source_price=Decimal("100"),
        observed_price=Decimal("100"),
        price_drift_bps=Decimal("0"),
        price_source="test",
        allocation_pct=Decimal("0.2"),
        allocation_usd=Decimal("100"),
        source_perp_equity_usd=Decimal("1000"),
        source_exposure_pct=Decimal("0.05"),
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    result = await client.submit_order(account=account, intent=intent)

    assert result.status == "filled"
    assert exchange.events == ["update_leverage", "order"]
    assert exchange.leverage_updates == [
        {
            "coin": "BTC",
            "leverage": 5,
            "is_cross": True,
        }
    ]
    assert exchange.orders == [
        {
            "coin": "BTC",
            "is_buy": True,
            "size": 0.5,
            "limit_price": 100.25,
            "order_type": {"limit": {"tif": "Ioc"}},
            "reduce_only": False,
            "cloid": "0x" + "a" * 32,
        }
    ]
    assert result.raw_response["leverageUpdate"] == {
        "coin": "BTC",
        "leverage": 5,
        "isCross": True,
        "marginMode": "cross",
        "response": {"status": "ok", "response": {"type": "default"}},
    }


@pytest.mark.asyncio
async def test_live_client_copies_isolated_margin_mode_before_entry() -> None:
    exchange = FakeExchange()
    client = HyperliquidLiveTradingClient(
        settings=live_test_settings(),
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )

    result = await client.submit_order(
        account=live_test_account(status="enabled"),
        intent=live_test_intent(
            leverage=Decimal("1"),
            margin_mode="isolated",
        ),
    )

    assert exchange.leverage_updates == [
        {
            "coin": "BTC",
            "leverage": 1,
            "is_cross": False,
        }
    ]
    assert result.raw_response["leverageUpdate"]["marginMode"] == "isolated"
    assert result.raw_response["leverageUpdate"]["isCross"] is False


@pytest.mark.asyncio
async def test_live_client_syncs_margin_setting_without_submitting_order() -> None:
    exchange = FakeExchange()
    client = HyperliquidLiveTradingClient(
        settings=live_test_settings(),
        exchange_factory=lambda _account: exchange,
    )

    result = await client.update_margin_setting(
        account=live_test_account(status="enabled"),
        coin="BTC",
        leverage=Decimal("1"),
        margin_mode="isolated",
    )

    assert exchange.events == ["update_leverage"]
    assert exchange.orders == []
    assert result["leverage"] == 1
    assert result["marginMode"] == "isolated"


@pytest.mark.asyncio
async def test_live_client_does_not_submit_when_leverage_update_is_rejected() -> None:
    exchange = FakeExchange(
        leverage_update_response={
            "status": "err",
            "response": "Leverage update rejected",
        }
    )
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )

    with pytest.raises(
        HyperliquidLiveOrderRejectedError,
        match="leverage update was rejected before order submission",
    ):
        await client.submit_order(
            account=live_test_account(status="enabled"),
            intent=live_test_intent(leverage=Decimal("3")),
        )

    assert exchange.events == ["update_leverage"]
    assert exchange.leverage_updates == [
        {
            "coin": "BTC",
            "leverage": 3,
            "is_cross": True,
        }
    ]
    assert exchange.orders == []


def test_live_order_wire_price_rounds_without_worse_limit() -> None:
    assert live_order_wire_price(
        Decimal("63.930449"),
        is_buy=True,
        max_decimal_places=4,
    ) == Decimal("63.9300")
    assert live_order_wire_price(
        Decimal("63.930449"),
        is_buy=False,
        max_decimal_places=4,
    ) == Decimal("63.9310")


def test_live_order_wire_values_adjust_min_order_after_lot_rounding() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"HYPE": 0},
            size_decimals={0: 2},
        )
    )
    intent = live_test_intent(
        coin="HYPE",
        size=Decimal("0.157447565719185"),
        limit_price=Decimal("63.930449"),
        notional_usd=Decimal("10.07"),
        source_price=Decimal("63.930449"),
        observed_price=Decimal("63.930449"),
    )

    values = live_order_wire_values(
        intent,
        exchange=exchange,
        min_order_notional_usd=Decimal("10"),
        adjust_to_min_order=True,
    )

    assert values.size == Decimal("0.16")
    assert values.limit_price == Decimal("63.9300")
    assert values.notional_usd == Decimal("10.228800")
    assert values.size_decimals == 2
    assert values.price_decimals == 4


def test_live_order_wire_values_adds_buffer_after_price_and_lot_rounding() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"HYPE": 0},
            size_decimals={0: 4},
        )
    )
    intent = live_test_intent(
        coin="HYPE",
        size=Decimal("0.064797"),
        limit_price=Decimal("154.32804"),
        notional_usd=Decimal("10"),
        source_price=Decimal("154.32804"),
        observed_price=Decimal("154.32804"),
    )

    values = live_order_wire_values(
        intent,
        exchange=exchange,
        min_order_notional_usd=Decimal("10"),
        min_order_notional_buffer_usd=Decimal("0.10"),
        adjust_to_min_order=True,
    )

    assert values.size == Decimal("0.0655")
    assert values.limit_price == Decimal("154.32")
    assert values.notional_usd == Decimal("10.107960")
    assert values.size_decimals == 4
    assert values.price_decimals == 2


def test_live_order_wire_values_adjusts_reduce_only_dust_close_to_min_order() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"BIO": 0},
            size_decimals={0: 0},
        )
    )
    intent = live_test_intent(
        coin="BIO",
        action="close",
        side="short",
        is_buy=True,
        reduce_only=True,
        size=Decimal("303"),
        limit_price=Decimal("0.031077"),
        notional_usd=Decimal("9.416331"),
        source_price=Decimal("0.031077"),
        observed_price=Decimal("0.031077"),
    )

    values = live_order_wire_values(
        intent,
        exchange=exchange,
        min_order_notional_usd=Decimal("10"),
        adjust_to_min_order=True,
    )

    assert values.size == Decimal("322")
    assert values.limit_price == Decimal("0.031077")
    assert values.notional_usd == Decimal("10.006794")


@pytest.mark.asyncio
async def test_live_client_submits_hyperliquid_wire_safe_values() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"HYPE": 0},
            size_decimals={0: 2},
        )
    )
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="enabled")
    intent = live_test_intent(
        coin="HYPE",
        size=Decimal("0.157447565719185"),
        limit_price=Decimal("63.930449"),
        notional_usd=Decimal("10.07"),
        source_price=Decimal("63.930449"),
        observed_price=Decimal("63.930449"),
    )

    result = await client.submit_order(account=account, intent=intent)

    assert result.status == "filled"
    assert result.submitted_size == Decimal("0.16")
    assert result.submitted_limit_price == Decimal("63.9300")
    assert result.submitted_notional_usd == Decimal("10.228800")
    assert exchange.orders[0]["size"] == 0.16
    assert exchange.orders[0]["limit_price"] == 63.93
    assert result.raw_response["clientOrderRequest"] == {
        "size": "0.16",
        "limitPrice": "63.93",
        "notionalUsd": "10.2288",
        "sizeDecimals": 2,
        "priceDecimals": 4,
    }


@pytest.mark.asyncio
async def test_live_client_submits_prefixed_dex_market_as_sdk_base_coin() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"SNDK": 110000},
            size_decimals={110000: 4},
        )
    )
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="enabled")
    intent = live_test_intent(
        coin="xyz:SNDK",
        size=Decimal("0.004752"),
        limit_price=Decimal("2104.4004"),
        notional_usd=Decimal("10"),
        source_price=Decimal("2104.4004"),
        observed_price=Decimal("2104.4004"),
    )

    result = await client.submit_order(account=account, intent=intent)

    assert result.status == "filled"
    assert exchange.orders[0]["coin"] == "SNDK"
    assert result.submitted_size == Decimal("0.0048")
    assert result.submitted_limit_price == Decimal("2104.4")
    assert result.submitted_notional_usd == Decimal("10.10112")


@pytest.mark.asyncio
async def test_live_client_submits_prefixed_dex_market_as_sdk_prefixed_coin() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"xyz:SNDK": 110000},
            size_decimals={110000: 4},
        )
    )
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="enabled")
    intent = live_test_intent(
        coin="xyz:SNDK",
        size=Decimal("0.004752"),
        limit_price=Decimal("2104.4004"),
        notional_usd=Decimal("10"),
        source_price=Decimal("2104.4004"),
        observed_price=Decimal("2104.4004"),
    )

    result = await client.submit_order(account=account, intent=intent)

    assert result.status == "filled"
    assert exchange.orders[0]["coin"] == "xyz:SNDK"
    assert result.submitted_size == Decimal("0.0048")
    assert result.submitted_limit_price == Decimal("2104.4")
    assert result.submitted_notional_usd == Decimal("10.10112")
    assert result.raw_response["clientOrderRequest"]["priceDecimals"] == 2


@pytest.mark.asyncio
async def test_live_client_rejects_market_missing_from_sdk_metadata() -> None:
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"HYPE": 0},
            size_decimals={0: 2},
        )
    )
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="enabled")
    intent = live_test_intent(
        coin="xyz:SNDK",
        size=Decimal("0.004752"),
        limit_price=Decimal("2104.4004"),
        notional_usd=Decimal("10"),
        source_price=Decimal("2104.4004"),
        observed_price=Decimal("2104.4004"),
    )

    with pytest.raises(
        HyperliquidLiveOrderRejectedError,
        match="Live order market is not available for exchange submission: xyz:SNDK.",
    ):
        await client.submit_order(account=account, intent=intent)

    assert exchange.orders == []


@pytest.mark.asyncio
async def test_live_client_translates_sdk_market_key_error() -> None:
    exchange = KeyErrorExchange()
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="enabled")
    intent = live_test_intent(coin="xyz:SNDK")

    with pytest.raises(
        HyperliquidLiveOrderRejectedError,
        match="Live order market is not available for exchange submission: xyz:SNDK.",
    ):
        await client.submit_order(account=account, intent=intent)


@pytest.mark.asyncio
async def test_live_client_exit_only_blocks_entries() -> None:
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: FakeExchange(),
        cloid_factory=lambda value: value,
    )
    account = TradingAccount(
        key="live_test",
        account_type="live",
        label="Live Test",
        status="exit_only",
        network="testnet",
    )
    intent = TradeIntent(
        account_key="live_test",
        account_type="live",
        source_wallet="0xsource",
        source_fill_id="fill-1",
        sequence_index=0,
        client_order_id="0x" + "a" * 32,
        coin="BTC",
        action="open",
        side="long",
        is_buy=True,
        reduce_only=False,
        size=Decimal("0.5"),
        notional_usd=Decimal("50"),
        margin_usd=Decimal("10"),
        leverage=Decimal("5"),
        limit_price=Decimal("100.25"),
        source_price=None,
        observed_price=None,
        price_drift_bps=None,
        price_source=None,
        allocation_pct=None,
        allocation_usd=None,
        source_perp_equity_usd=None,
        source_exposure_pct=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    with pytest.raises(HyperliquidLiveTradingConfigurationError):
        await client.submit_order(account=account, intent=intent)


@pytest.mark.asyncio
async def test_live_client_blocks_network_mismatch() -> None:
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: FakeExchange(),
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="enabled")
    account.network = "mainnet"
    intent = live_test_intent()

    with pytest.raises(HyperliquidLiveTradingConfigurationError):
        await client.submit_order(account=account, intent=intent)


def test_live_client_accepts_entry_without_local_max_notional() -> None:
    settings = live_test_settings()
    client = HyperliquidLiveTradingClient(settings=settings)
    account = live_test_account(status="enabled")
    intent = live_test_intent(notional_usd=Decimal("1000000"))

    client.validate_account_order(account=account, intent=intent)


@pytest.mark.asyncio
async def test_live_client_submits_reduce_only_dust_close_with_min_wire_size() -> None:
    settings = live_test_settings()
    settings.live_trading_min_order_notional_usd = Decimal("10")
    exchange = FakeExchange(
        info=FakeInfo(
            assets={"BIO": 0},
            size_decimals={0: 0},
        )
    )
    exchange.update_leverage = None  # type: ignore[method-assign]
    client = HyperliquidLiveTradingClient(
        settings=settings,
        exchange_factory=lambda _account: exchange,
        cloid_factory=lambda value: value,
    )
    account = live_test_account(status="exit_only")
    intent = live_test_intent(
        coin="BIO",
        action="close",
        side="short",
        is_buy=True,
        reduce_only=True,
        size=Decimal("303"),
        limit_price=Decimal("0.031077"),
        notional_usd=Decimal("9.416331"),
        source_price=Decimal("0.031077"),
        observed_price=Decimal("0.031077"),
    )

    result = await client.submit_order(account=account, intent=intent)

    assert result.status == "filled"
    assert exchange.events == ["order"]
    assert exchange.leverage_updates == []
    assert exchange.orders[0]["size"] == 322.0
    assert exchange.orders[0]["reduce_only"] is True


def live_test_settings() -> Settings:
    settings = Settings()
    settings.hyperliquid_network = "testnet"
    settings.hyperliquid_private_key = "0x" + "1" * 64
    settings.hyperliquid_wallet_address = "0x" + "2" * 40
    settings.live_trading_enabled = True
    return settings


def mainnet_live_test_settings() -> Settings:
    settings = live_test_settings()
    settings.hyperliquid_network = "mainnet"
    return settings


def live_test_account(*, status: str) -> TradingAccount:
    return TradingAccount(
        key="live_test",
        account_type="live",
        label="Live Test",
        status=status,
        network="testnet",
        wallet_address="0x" + "2" * 40,
    )


def live_test_intent(
    *,
    coin: str = "BTC",
    action: str = "open",
    side: str = "long",
    is_buy: bool = True,
    reduce_only: bool = False,
    size: Decimal = Decimal("0.5"),
    notional_usd: Decimal = Decimal("50"),
    limit_price: Decimal = Decimal("100.25"),
    source_price: Decimal = Decimal("100"),
    observed_price: Decimal = Decimal("100"),
    leverage: Decimal = Decimal("5"),
    margin_mode: MarginMode = "cross",
) -> TradeIntent:
    return TradeIntent(
        account_key="live_test",
        account_type="live",
        source_wallet="0xsource",
        source_fill_id="fill-1",
        sequence_index=0,
        client_order_id="0x" + "a" * 32,
        coin=coin,
        action=action,
        side=side,
        is_buy=is_buy,
        reduce_only=reduce_only,
        size=size,
        notional_usd=notional_usd,
        margin_usd=Decimal("10"),
        leverage=leverage,
        limit_price=limit_price,
        source_price=source_price,
        observed_price=observed_price,
        price_drift_bps=Decimal("0"),
        price_source="test",
        allocation_pct=Decimal("0.2"),
        allocation_usd=Decimal("100"),
        source_perp_equity_usd=Decimal("1000"),
        source_exposure_pct=Decimal("0.05"),
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        margin_mode=margin_mode,
    )


class CountingExchangeFactory:
    def __init__(self, *exchanges: FakeExchange) -> None:
        self.exchanges = list(exchanges)
        self.calls = 0

    def __call__(self, _account: TradingAccount) -> FakeExchange:
        self.calls += 1
        return self.exchanges[min(self.calls, len(self.exchanges)) - 1]


def cached_live_client(
    factory: CountingExchangeFactory,
    *,
    now: list[float] | None = None,
) -> HyperliquidLiveTradingClient:
    clock = now if now is not None else [1000.0]
    return HyperliquidLiveTradingClient(
        settings=live_test_settings(),
        exchange_factory=factory,
        cloid_factory=lambda value: value,
        clock=lambda: clock[0],
    )


@pytest.mark.asyncio
async def test_live_client_reuses_the_exchange_and_skips_unchanged_leverage() -> None:
    exchange = FakeExchange()
    factory = CountingExchangeFactory(exchange)
    client = cached_live_client(factory)
    account = live_test_account(status="enabled")

    await client.submit_order(account=account, intent=live_test_intent())
    second = await client.submit_order(account=account, intent=live_test_intent())

    assert factory.calls == 1
    assert exchange.events == ["update_leverage", "order", "order"]
    assert "leverageUpdate" not in second.raw_response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        {"leverage": Decimal("3")},
        {"margin_mode": "isolated"},
    ],
)
async def test_live_client_resends_leverage_when_the_setting_changes(
    changed: dict[str, object],
) -> None:
    exchange = FakeExchange()
    client = cached_live_client(CountingExchangeFactory(exchange))
    account = live_test_account(status="enabled")

    await client.submit_order(account=account, intent=live_test_intent())
    await client.submit_order(account=account, intent=live_test_intent(**changed))  # type: ignore[arg-type]

    assert exchange.events == ["update_leverage", "order", "update_leverage", "order"]


@pytest.mark.asyncio
async def test_live_client_resends_leverage_after_it_ages_out() -> None:
    now = [1000.0]
    exchange = FakeExchange()
    client = cached_live_client(CountingExchangeFactory(exchange), now=now)
    account = live_test_account(status="enabled")

    await client.submit_order(account=account, intent=live_test_intent())
    now[0] += hyperliquid_live_client.APPLIED_LEVERAGE_MAX_AGE_SECONDS + 1
    await client.submit_order(account=account, intent=live_test_intent())

    assert exchange.events.count("update_leverage") == 2


def observe_exchange_refresh(
    client: HyperliquidLiveTradingClient, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    """Signal after the worker publishes the exchange or sets its retry deadline."""
    loop = asyncio.get_running_loop()
    completed = asyncio.Event()
    refresh = client._refresh_exchange

    def observed(
        key: hyperliquid_live_client.ExchangeCacheKey, account: TradingAccount, coin: str | None
    ) -> None:
        refresh(key, account, coin)
        loop.call_soon_threadsafe(completed.set)

    monkeypatch.setattr(client, "_refresh_exchange", observed)
    return completed


@pytest.mark.asyncio
async def test_live_client_reloads_an_expired_exchange_without_delaying_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    stale = FakeExchange()
    fresh = FakeExchange()
    factory = CountingExchangeFactory(stale, fresh)
    client = cached_live_client(factory, now=now)
    account = live_test_account(status="enabled")

    await client.submit_order(account=account, intent=live_test_intent())
    completed = observe_exchange_refresh(client, monkeypatch)
    now[0] += hyperliquid_live_client.EXCHANGE_CACHE_MAX_AGE_SECONDS + 1
    await client.submit_order(account=account, intent=live_test_intent())
    assert len(stale.orders) == 2

    await asyncio.wait_for(completed.wait(), timeout=5)
    await client.submit_order(account=account, intent=live_test_intent())

    assert factory.calls == 2
    assert len(fresh.orders) == 1


@pytest.mark.asyncio
async def test_failed_exchange_reload_keeps_serving_and_retries_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    exchange = FakeExchange()
    builds: list[str] = []

    def flaky_factory(_account: TradingAccount) -> FakeExchange:
        builds.append("build")
        if len(builds) == 2:
            raise RuntimeError("metadata unavailable")
        return exchange

    client = HyperliquidLiveTradingClient(
        settings=live_test_settings(),
        exchange_factory=flaky_factory,
        cloid_factory=lambda value: value,
        clock=lambda: now[0],
    )
    account = live_test_account(status="enabled")
    await client.submit_order(account=account, intent=live_test_intent())
    completed = observe_exchange_refresh(client, monkeypatch)
    now[0] += hyperliquid_live_client.EXCHANGE_CACHE_MAX_AGE_SECONDS + 1

    await client.submit_order(account=account, intent=live_test_intent())
    await asyncio.wait_for(completed.wait(), timeout=5)
    completed.clear()
    await client.submit_order(account=account, intent=live_test_intent())
    assert len(builds) == 2

    now[0] += hyperliquid_live_client.EXCHANGE_REFRESH_RETRY_SECONDS + 1
    await client.submit_order(account=account, intent=live_test_intent())
    await asyncio.wait_for(completed.wait(), timeout=5)

    assert len(builds) == 3
    assert len(exchange.orders) == 4


@pytest.mark.asyncio
async def test_live_client_reloads_metadata_once_for_a_newly_listed_market() -> None:
    stale = FakeExchange(info=FakeInfo(assets={"HYPE": 0}, size_decimals={0: 2}))
    fresh = FakeExchange(info=FakeInfo(assets={"HYPE": 0, "BTC": 1}, size_decimals={0: 2, 1: 5}))
    factory = CountingExchangeFactory(stale, fresh)
    client = cached_live_client(factory)

    result = await client.submit_order(
        account=live_test_account(status="enabled"),
        intent=live_test_intent(),
    )

    assert result.status == "filled"
    assert factory.calls == 2
    assert stale.orders == []
    assert len(fresh.orders) == 1


@pytest.mark.asyncio
async def test_margin_setting_sync_is_remembered_for_the_next_entry() -> None:
    exchange = FakeExchange()
    client = cached_live_client(CountingExchangeFactory(exchange))
    account = live_test_account(status="enabled")

    await client.update_margin_setting(
        account=account,
        coin="BTC",
        leverage=Decimal("5"),
        margin_mode="cross",
    )
    await client.submit_order(account=account, intent=live_test_intent())

    assert exchange.events == ["update_leverage", "order"]


class ExpiryTrackingExchange(FakeExchange):
    """Records the expiry each action would be signed with, like the SDK exchange."""

    def __init__(self) -> None:
        super().__init__()
        self.expires_after: int | None = None
        self.signed_with_expiry: list[tuple[str, bool]] = []

    def set_expires_after(self, expires_after: int | None) -> None:
        self.expires_after = expires_after

    def update_leverage(self, leverage: int, coin: str, is_cross: bool = True) -> dict[str, object]:
        self.signed_with_expiry.append(("update_leverage", self.expires_after is not None))
        return super().update_leverage(leverage, coin, is_cross)

    def order(self, *args: object, **kwargs: object) -> dict[str, object]:
        self.signed_with_expiry.append(("order", self.expires_after is not None))
        return super().order(*args, **kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_order_expiry_does_not_leak_into_later_exchange_actions() -> None:
    exchange = ExpiryTrackingExchange()
    client = cached_live_client(CountingExchangeFactory(exchange))
    account = live_test_account(status="enabled")

    await client.submit_order(account=account, intent=live_test_intent())
    expiry_after_order = exchange.expires_after
    await client.update_margin_setting(
        account=account,
        coin="BTC",
        leverage=Decimal("7"),
        margin_mode="cross",
    )

    assert expiry_after_order is None
    assert exchange.signed_with_expiry == [
        ("update_leverage", True),
        ("order", True),
        ("update_leverage", False),
    ]


@pytest.mark.asyncio
async def test_order_expiry_is_cleared_when_the_order_is_rejected() -> None:
    class RejectingExchange(ExpiryTrackingExchange):
        def order(self, *args: object, **kwargs: object) -> dict[str, object]:
            raise KeyError("BTC")

    exchange = RejectingExchange()
    client = cached_live_client(CountingExchangeFactory(exchange))

    with pytest.raises(HyperliquidLiveOrderRejectedError):
        await client.submit_order(
            account=live_test_account(status="enabled"),
            intent=live_test_intent(),
        )

    assert exchange.expires_after is None
