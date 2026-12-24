"""The wallet app source: file download, per-user sums, screen and settings."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import httpx
import lz4.frame
import pytest

from app.core.config import Settings
from app.integrations import hyperliquid_builder_fills_client as client_module
from app.integrations.hyperliquid_builder_fills_client import (
    HyperliquidBuilderFillsClient,
    HyperliquidBuilderFillsError,
)
from app.services import discovery_service
from app.services.discovery_service import (
    HYPERLIQUID_BUILDER_FILLS_SOURCE,
    DiscoverySourceUnavailableError,
    fetch_discovery_source,
    list_discovery_sources,
)
from app.services.hyperliquid_builder_fills_source import (
    BuilderFillsScreen,
    BuilderUser,
    add_fills,
    read_builder_fills,
    screen_builder_users,
)

APP_A = "0x" + "a" * 40
APP_B = "0x" + "b" * 40
USER_1 = "0x" + "1" * 40
USER_2 = "0x" + "2" * 40
USER_3 = "0x" + "3" * 40
TODAY = date(2026, 12, 24)
HEADER = (
    "time,user,coin,side,px,sz,crossed,special_trade_type,tif,is_trigger,"
    "counterparty,closed_pnl,twap_id,builder_fee"
)


def fill(
    user: str,
    *,
    coin: str = "BTC",
    price: str = "100",
    size: str = "1",
    pnl: str = "0",
    fee: str = "0",
) -> str:
    return f"2026-12-21T00:00:00Z,{user},{coin},B,{price},{size},true,Na,Ioc,false,0x0,{pnl},,{fee}"


def fills_file(*rows: str, header: str = HEADER) -> bytes:
    return lz4.frame.compress("\n".join([header, *rows, ""]).encode())


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "RETRY_DELAY_SECONDS", 0)


def fills_client(
    handler: Callable[[httpx.Request], httpx.Response],
    **settings: object,
) -> HyperliquidBuilderFillsClient:
    return HyperliquidBuilderFillsClient(
        Settings(_env_file=None, **settings), transport=httpx.MockTransport(handler)
    )


def published(files: dict[tuple[str, str], bytes]) -> Callable[[httpx.Request], httpx.Response]:
    """Serves files by (builder, day) and answers like the storage for all others."""

    def handler(request: httpx.Request) -> httpx.Response:
        builder, name = request.url.path.split("/")[-2:]
        payload = files.get((builder, name.removesuffix(".csv.lz4")))
        return httpx.Response(403) if payload is None else httpx.Response(200, content=payload)

    return handler


def test_fills_are_summed_per_user_after_fees_and_without_spot_or_outcome_markets() -> None:
    users: dict[str, BuilderUser] = {}
    first_day = fills_file(
        fill(USER_1, size="10", fee="0.5"),
        fill(USER_1.upper().replace("0X", "0x"), coin="xyz:GOLD", size="10", pnl="50", fee="0.5"),
        fill(USER_1, coin="@107", size="1000", pnl="900"),
        fill(USER_1, coin="PURR/USDC", size="1000", pnl="900"),
        fill(USER_1, coin="#12", size="1000", pnl="900"),
        fill(USER_2, pnl="-3"),
    )

    count = add_fills(users, first_day, app="A", day=date(2026, 12, 21), fee_rate=0.001)
    # The same day through another app is still one active day.
    add_fills(users, fills_file(fill(USER_1)), app="B", day=date(2026, 12, 21), fee_rate=0.001)
    add_fills(users, fills_file(fill(USER_1)), app="B", day=date(2026, 12, 20), fee_rate=0.001)

    assert count == 3
    assert set(users) == {USER_1, USER_2}
    assert users[USER_1].app == "A"
    assert users[USER_1].active_days == 2
    assert users[USER_1].closing_fills == 1
    assert users[USER_1].volume_usd == pytest.approx(2200)
    # 50 closed, less 1 to the app and 0.1% of 2,200 to the exchange.
    assert users[USER_1].net_pnl_usd == pytest.approx(46.8)
    assert users[USER_2].closing_fills == 1


def user(**overrides: float) -> BuilderUser:
    values = {
        "active_days": 8,
        "closing_fills": 20,
        "volume_usd": 40_000.0,
        "net_pnl_usd": 1000.0,
    } | overrides
    return BuilderUser(app="A", **values)  # type: ignore[arg-type]


SCREEN = BuilderFillsScreen(min_active_days=8, min_closing_fills=20, min_net_pnl_usd=1000)


@pytest.mark.parametrize("below", [{"active_days": 7}, {"closing_fills": 19}, {"net_pnl_usd": 999}])
def test_screen_needs_every_threshold(below: dict[str, float]) -> None:
    matches = screen_builder_users({USER_1: user(), USER_2: user(**below)}, screen=SCREEN)

    assert [address for address, _ in matches] == [USER_1]


def test_screen_ranks_profit_from_many_modest_trades_first() -> None:
    users = {
        # Half a trade's volume in profit: one large bet can have made it.
        USER_1: user(net_pnl_usd=5000.0, volume_usd=200_000.0),
        USER_2: user(net_pnl_usd=1000.0, closing_fills=200),
        USER_3: user(net_pnl_usd=1000.0, closing_fills=200),
    }

    assert [address for address, _ in screen_builder_users(users, screen=SCREEN)] == [
        USER_2,
        USER_3,
        USER_1,
    ]


async def test_window_ends_at_the_newest_published_day() -> None:
    files = {
        (APP_A, "20261222"): fills_file(fill(USER_1)),
        (APP_A, "20261221"): fills_file(fill(USER_1)),
        # App B has published one day less.
        (APP_B, "20261221"): fills_file(fill(USER_2)),
        # Older than the window of two days.
        (APP_A, "20261220"): fills_file(fill(USER_3)),
    }

    async with fills_client(published(files)) as client:
        window = await read_builder_fills(
            client, builders={"A": APP_A, "B": APP_B}, days=2, fee_rate=0, today=TODAY
        )

    assert window is not None
    assert window.newest_day == date(2026, 12, 22)
    assert window.files_by_app == {"A": 2, "B": 1}
    assert window.fills == 3
    assert set(window.users) == {USER_1, USER_2}


async def test_no_published_file_gives_no_window() -> None:
    async with fills_client(published({})) as client:
        window = await read_builder_fills(
            client, builders={"A": APP_A}, days=2, fee_rate=0, today=TODAY
        )

    assert window is None


@pytest.mark.parametrize(
    "payload",
    [
        fills_file(fill(USER_1), header=HEADER.replace("closed_pnl", "pnl")),
        fills_file(fill(USER_1, price="n/a")),
        fills_file(*[fill(USER_1)] * 100)[:-40],
        b"not lz4",
    ],
    ids=["renamed column", "bad number", "cut off", "other format"],
)
async def test_an_unreadable_file_fails_the_source(payload: bytes) -> None:
    async with fills_client(published({(APP_A, "20261221"): payload})) as client:
        with pytest.raises(HyperliquidBuilderFillsError, match="A fills of 2026-12-21"):
            await read_builder_fills(client, builders={"A": APP_A}, days=1, fee_rate=0, today=TODAY)


@pytest.mark.parametrize(("network", "folder"), [("mainnet", "Mainnet"), ("testnet", "Testnet")])
async def test_client_retries_a_failing_request_and_reads_the_network_files(
    network: str, folder: str
) -> None:
    answers = [httpx.Response(503), httpx.Response(200, content=b"data")]
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return answers.pop(0)

    async with fills_client(handler, hyperliquid_network=network) as client:
        payload = await client.get_day(APP_A.upper().replace("0X", "0x"), date(2026, 12, 1))

    assert payload == b"data"
    expected = f"https://stats-data.hyperliquid.xyz/{folder}/builder_fills"
    assert urls == [f"{expected}/{APP_A}/20261201.csv.lz4"] * 2


async def test_client_gives_up_after_three_attempts() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    async with fills_client(handler) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_day(APP_A, TODAY)

    assert len(requests) == 3


async def test_client_refuses_a_file_above_the_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "MAX_FILE_BYTES", 3)

    async with fills_client(lambda _: httpx.Response(200, content=b"1234")) as client:
        with pytest.raises(HyperliquidBuilderFillsError, match="larger than 3 bytes"):
            await client.get_day(APP_A, TODAY)


def source_settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "discovery_hyperliquid_builder_fills_builders": {"Phantom": APP_A},
            "discovery_hyperliquid_builder_fills_days": 1,
            "discovery_hyperliquid_builder_fills_min_active_days": 1,
            "discovery_hyperliquid_builder_fills_min_closing_fills": 1,
            "discovery_hyperliquid_builder_fills_min_net_pnl_usd": Decimal("10"),
        }
        | overrides,
    )


async def test_source_returns_every_match_and_caps_new_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = fills_file(
        fill(USER_1, pnl="50.045"),
        fill(USER_2, pnl="90.045"),
        fill(USER_3, pnl="5"),
        fill("not-an-address", pnl="500"),
    )

    def client(settings: Settings) -> HyperliquidBuilderFillsClient:
        return HyperliquidBuilderFillsClient(
            settings,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=payload)),
        )

    monkeypatch.setattr(discovery_service, "HyperliquidBuilderFillsClient", client)

    result = await fetch_discovery_source(
        HYPERLIQUID_BUILDER_FILLS_SOURCE, limit=1, settings=source_settings()
    )

    assert [candidate.wallet_address for candidate in result.candidates] == [USER_2, USER_1]
    best = result.candidates[0]
    assert best.source == HYPERLIQUID_BUILDER_FILLS_SOURCE
    assert (best.source_label, best.source_cohort) == ("Phantom user #2", "Phantom")
    # 90.045 less the 0.045% exchange fee on 100 USD.
    assert best.source_pnl == Decimal("90.0")
    # The files say nothing about the account, so its size is judged on the equity curve.
    assert best.account_value is None and best.source_roi is None
    assert (result.fetched, result.skipped, result.max_new) == (3, 1, 1)
    assert result.metadata["filesByApp"] == {"Phantom": 1}
    assert result.metadata["users"] == 4


async def test_source_without_apps_is_not_configured() -> None:
    settings = source_settings(discovery_hyperliquid_builder_fills_builders={})

    with pytest.raises(DiscoverySourceUnavailableError, match="No wallet apps"):
        await fetch_discovery_source(HYPERLIQUID_BUILDER_FILLS_SOURCE, limit=1, settings=settings)

    listed = {item.key: item for item in (await list_discovery_sources(settings=settings)).items}
    assert listed[HYPERLIQUID_BUILDER_FILLS_SOURCE].configured is False
    assert listed[HYPERLIQUID_BUILDER_FILLS_SOURCE].provider == "hyperliquid"
    assert listed[HYPERLIQUID_BUILDER_FILLS_SOURCE].notes is not None


async def test_source_fails_when_nothing_is_published(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        discovery_service,
        "HyperliquidBuilderFillsClient",
        lambda settings: HyperliquidBuilderFillsClient(
            settings, transport=httpx.MockTransport(published({}))
        ),
    )

    with pytest.raises(DiscoverySourceUnavailableError, match="No builder fills files"):
        await fetch_discovery_source(
            HYPERLIQUID_BUILDER_FILLS_SOURCE, limit=1, settings=source_settings()
        )


def test_settings_reject_a_bad_app_address_and_interval() -> None:
    with pytest.raises(ValueError, match=r"builders\['Phantom'\] must be an address"):
        source_settings(discovery_hyperliquid_builder_fills_builders={"Phantom": "0x12"})
    with pytest.raises(ValueError, match="discovery_import_source_min_interval_hours"):
        source_settings(discovery_import_source_min_interval_hours={"hyperdash_cohorts": -1})
