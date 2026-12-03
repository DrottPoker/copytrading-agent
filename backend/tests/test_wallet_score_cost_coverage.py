"""Cost coverage: the wallet's realized edge against the cost of copying its trades."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from app.core.config import Settings
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.market_fees import MarketFeeSchedule, MarketFeeTerms
from app.services.source_trade_reconstruction_service import (
    ReconstructedSourceTrade,
    ReconstructedWalletTrades,
)
from app.services.wallet_score_service import (
    WalletScoreMetrics,
    base_metrics_from_row,
    calculate_wallet_score,
    copyability_score_items,
    cost_coverage_ratio,
    cost_coverage_score_cap,
    metric_with_copy_cost,
    metrics_with_copy_cost,
    metrics_with_reconstructed_trades,
    score_snapshot_record,
)
from tests.test_wallet_score_risk import wallet_metrics

NOW = datetime.fromtimestamp(1_781_000_000, UTC)
WALLET = "0x1111111111111111111111111111111111111111"
# A HIP-3 market at fee scale 1 costs twice the base rate, a fifth of it in growth mode.
GOLD_TERMS = MarketFeeTerms(deployer_fee_scale=Decimal("1"))
TSLA_TERMS = MarketFeeTerms(deployer_fee_scale=Decimal("1"), growth_mode=True)


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def healthy_metrics(**overrides: object) -> WalletScoreMetrics:
    return replace(wallet_metrics(current_drawdown_pct=Decimal("0")), **overrides)


def thin_edge_metrics(config: Settings) -> WalletScoreMetrics:
    # 228 USD gross on 200,000 USD traded; copying costs 0.095% of it, 190 USD.
    return metric_with_copy_cost(
        healthy_metrics(
            total_pnl_usd=Decimal("228"),
            traded_notional_by_coin=(("BTC", Decimal("200000")),),
        ),
        fee_terms={},
        settings=config,
    )


def source_trade(
    coin: str,
    *,
    status: str,
    entry_size: str,
    closed_size: str,
    entry_notional: str,
    close_notional: str,
    realized_pnl: str,
) -> ReconstructedSourceTrade:
    return ReconstructedSourceTrade(
        id=f"{coin}:{status}:{entry_notional}",
        wallet_address=WALLET,
        coin=coin,
        side="long",
        status=status,
        opened_at_ms=1_780_000_000_000,
        closed_at_ms=1_780_003_600_000 if status == "closed" else None,
        duration_ms=3_600_000 if status == "closed" else None,
        entry_size=Decimal(entry_size),
        closed_size=Decimal(closed_size),
        remaining_size=Decimal(entry_size) - Decimal(closed_size),
        entry_notional_usd=Decimal(entry_notional),
        close_notional_usd=Decimal(close_notional),
        average_entry_price=None,
        average_exit_price=None,
        realized_pnl_usd=Decimal(realized_pnl),
        fee_usd=Decimal("0"),
        net_pnl_usd=Decimal(realized_pnl),
        entry_fill_count=1,
        close_fill_count=1 if Decimal(closed_size) > 0 else 0,
    )


class RecordingFeeSchedule(MarketFeeSchedule):
    def __init__(self) -> None:
        super().__init__()
        self.requested: list[set[str]] = []

    async def terms_for(
        self,
        client: HyperliquidClient,
        coins: Iterable[str],
        *,
        now: datetime | None = None,
    ) -> dict[str, MarketFeeTerms]:
        wanted = set(coins)
        self.requested.append(wanted)
        return {coin: GOLD_TERMS for coin in wanted}


def test_traded_notional_holds_the_realized_part_of_each_trade() -> None:
    trades = ReconstructedWalletTrades(wallet_address=WALLET)
    trades.record_closed_trade_item(
        source_trade(
            "BTC",
            status="closed",
            entry_size="1",
            closed_size="1",
            entry_notional="1000",
            close_notional="1010",
            realized_pnl="10",
        ),
        start_24h_ms=0,
        start_7d_ms=0,
    )
    trades.record_closed_trade_item(
        source_trade(
            "ETH",
            status="closed",
            entry_size="1",
            closed_size="1",
            entry_notional="3000",
            close_notional="2970",
            realized_pnl="-30",
        ),
        start_24h_ms=0,
        start_7d_ms=0,
    )
    # Half of this open trade is closed, so half its entry counts.
    trades.record_open_trade_item(
        source_trade(
            "ETH",
            status="open",
            entry_size="2",
            closed_size="1",
            entry_notional="4000",
            close_notional="2100",
            realized_pnl="100",
        )
    )
    trades.record_open_trade_item(
        source_trade(
            "SOL",
            status="open",
            entry_size="5",
            closed_size="0",
            entry_notional="500",
            close_notional="0",
            realized_pnl="0",
        )
    )
    base = base_metrics_from_row(
        {
            "wallet_address": WALLET,
            "fill_count": 7,
            "first_fill_time_ms": 1_780_000_000_000,
            "last_activity_time_ms": 1_780_003_600_000,
            "liquidation_fill_count": 0,
            "liquidation_event_count": 0,
            "liquidation_notional_usd": Decimal("0"),
        }
    )

    metrics = metrics_with_reconstructed_trades(base, trades, settings=settings())

    assert metrics.traded_notional_by_coin == (
        ("BTC", Decimal("2010")),
        ("ETH", Decimal("10070")),
    )
    assert metrics.traded_notional_usd == (
        trades.realized_entry_notional_usd + trades.total_close_notional_usd
    )
    assert metrics.total_pnl_usd == Decimal("80")


def test_copy_cost_charges_each_market_its_taker_fee_plus_slippage() -> None:
    metric = healthy_metrics(
        traded_notional_by_coin=(
            ("BTC", Decimal("10000")),
            ("xyz:GOLD", Decimal("1000")),
            ("xyz:TSLA", Decimal("1000")),
        )
    )

    costed = metric_with_copy_cost(
        metric,
        fee_terms={"xyz:GOLD": GOLD_TERMS, "xyz:TSLA": TSLA_TERMS},
        settings=settings(),
    )

    # 0.045% fee and 0.05% slippage per traded dollar: BTC 9.50, GOLD 1.40, TSLA 0.59.
    assert costed.copy_cost_usd == Decimal("11.49")


def test_coverage_compares_gross_pnl_with_the_copy_cost() -> None:
    config = settings()
    # 60 USD gross, 18 USD of the wallet's own fees, 42 USD net. The copy pays its
    # own fees, held in the cost, so the wallet's fees must not count again.
    taker = metric_with_copy_cost(
        healthy_metrics(
            total_pnl_usd=Decimal("60"),
            total_fee_usd=Decimal("18"),
            net_pnl_usd=Decimal("42"),
            traded_notional_by_coin=(("BTC", Decimal("20000")),),
        ),
        fee_terms={},
        settings=config,
    )
    free = metric_with_copy_cost(
        taker,
        fee_terms={},
        settings=settings(
            paper_copy_fee_rate=Decimal("0"),
            scoring_copyability_cost_coverage_slippage_bps=Decimal("0"),
        ),
    )

    assert taker.copy_cost_usd == Decimal("19")
    assert cost_coverage_ratio(taker) == Decimal("3.1579")
    assert cost_coverage_ratio(free) is None
    assert cost_coverage_ratio(healthy_metrics()) is None


def test_cost_coverage_cap_scales_below_the_minimum_ratio() -> None:
    config = settings()

    def cap(coverage: Decimal | None, config: Settings = config) -> Decimal | None:
        return cost_coverage_score_cap(coverage, copy_source=False, settings=config)

    assert cap(Decimal("1.5")) is None
    assert cap(Decimal("1.49")) == Decimal("44.70")
    assert cap(Decimal("0.75")) == Decimal("22.50")
    assert cap(Decimal("0")) == Decimal("0.00")
    assert cap(Decimal("-2")) == Decimal("0.00")
    assert cap(None) is None
    assert (
        cap(
            Decimal("0.5"),
            settings(scoring_copyability_cost_coverage_min_ratio=Decimal("0")),
        )
        is None
    )


def test_a_copied_wallet_is_capped_only_below_the_retain_ratio() -> None:
    config = settings()

    def cap(coverage: Decimal, config: Settings = config) -> Decimal | None:
        return cost_coverage_score_cap(coverage, copy_source=True, settings=config)

    # Between the two ratios a copied wallet keeps its score and a new one is capped.
    assert cap(Decimal("1.3")) is None
    assert cost_coverage_score_cap(Decimal("1.3"), copy_source=False, settings=config) == Decimal(
        "39.00"
    )
    assert cap(Decimal("1.2")) is None
    # Below the retain ratio the cap is the same as for any other wallet.
    assert cap(Decimal("1.19")) == Decimal("35.70")
    assert cap(Decimal("0")) == Decimal("0.00")
    # A retain ratio above the minimum has no effect.
    strict = settings(scoring_copyability_cost_coverage_retain_ratio=Decimal("2"))
    assert cap(Decimal("1.6"), strict) is None
    assert cap(Decimal("1.4"), strict) == Decimal("42.00")
    assert (
        cap(
            Decimal("0.5"),
            settings(scoring_copyability_cost_coverage_min_ratio=Decimal("0")),
        )
        is None
    )


def test_a_thin_edge_caps_the_final_score_below_the_copy_floor() -> None:
    config = settings()
    uncapped = calculate_wallet_score(healthy_metrics(), settings=config, now=NOW)
    # 2,000 USD gross on 200,000 USD traded covers the 190 USD cost more than tenfold.
    wide = calculate_wallet_score(
        metric_with_copy_cost(
            healthy_metrics(traded_notional_by_coin=(("BTC", Decimal("200000")),)),
            fee_terms={},
            settings=config,
        ),
        settings=config,
        now=NOW,
    )
    thin = calculate_wallet_score(thin_edge_metrics(config), settings=config, now=NOW)

    assert uncapped.score > config.trading_copy_min_source_score
    assert wide.cost_coverage_ratio == Decimal("10.5263")
    assert wide.cost_coverage_score_cap is None
    assert wide.score == uncapped.score
    assert thin.cost_coverage_ratio == Decimal("1.2000")
    assert thin.cost_coverage_score_cap == Decimal("36.00")
    assert thin.score == Decimal("36.00")
    assert thin.copyability_score == uncapped.copyability_score


def test_a_copied_wallet_with_a_thin_edge_stays_above_the_copy_floor() -> None:
    config = settings()
    thin = thin_edge_metrics(config)
    copied = replace(thin, copy_source=True)
    # 226 USD gross covers the 190 USD cost 1.19 times, below the retain ratio.
    thinner = replace(copied, total_pnl_usd=Decimal("226"))

    new_score = calculate_wallet_score(thin, settings=config, now=NOW)
    copied_score = calculate_wallet_score(copied, settings=config, now=NOW)
    thinner_score = calculate_wallet_score(thinner, settings=config, now=NOW)

    assert new_score.score == Decimal("36.00")
    assert copied_score.cost_coverage_ratio == Decimal("1.2000")
    assert copied_score.cost_coverage_score_cap is None
    assert copied_score.score > config.trading_copy_min_source_score
    assert thinner_score.cost_coverage_ratio == Decimal("1.1895")
    assert thinner_score.cost_coverage_score_cap == Decimal("35.68")
    assert thinner_score.score == Decimal("35.68")


def test_score_detail_names_the_ratio_a_copied_wallet_has_to_hold() -> None:
    config = settings()
    copied = replace(thin_edge_metrics(config), copy_source=True)

    def detail(metrics: WalletScoreMetrics) -> str:
        return next(
            item.detail
            for item in copyability_score_items(metrics, settings=config)
            if item.key == "cost_coverage"
        )

    assert "already copied and keeps its score down to 1.2x" in detail(copied)
    thinner = detail(replace(copied, total_pnl_usd=Decimal("226")))
    assert "below the 1.2x a wallet that is already copied has to hold" in thinner
    assert "capped at 35.68" in thinner


def test_score_detail_and_snapshot_show_the_cost_coverage() -> None:
    config = settings()
    thin = thin_edge_metrics(config)
    breakdown = calculate_wallet_score(thin, settings=config, now=NOW)

    item = next(
        item
        for item in copyability_score_items(thin, settings=config)
        if item.key == "cost_coverage"
    )
    record = score_snapshot_record(thin, breakdown=breakdown, snapshot_date=NOW.date())

    assert item.effect == "cap"
    assert item.value_kind == "multiple"
    assert item.value == Decimal("1.2000")
    assert item.score is None
    assert item.weight is None
    assert "0.114% of every dollar entered and closed" in item.detail
    assert "costs 0.095% of it" in item.detail
    assert "capped at 36.00" in item.detail
    assert record["score_payload"]["costCoverageRatio"] == "1.2000"


async def test_copy_cost_reads_fee_terms_for_hip3_markets_only() -> None:
    config = settings()
    schedule = RecordingFeeSchedule()
    validator_only = healthy_metrics(traded_notional_by_coin=(("BTC", Decimal("10000")),))
    with_hip3 = healthy_metrics(
        wallet_address="0x2222222222222222222222222222222222222222",
        traded_notional_by_coin=(("BTC", Decimal("10000")), ("xyz:GOLD", Decimal("1000"))),
    )

    first = await metrics_with_copy_cost([validator_only], settings=config, fee_schedule=schedule)
    requested_for_validator_perps = list(schedule.requested)
    both = await metrics_with_copy_cost(
        [validator_only, with_hip3],
        settings=config,
        fee_schedule=schedule,
    )

    assert requested_for_validator_perps == []
    assert first[0].copy_cost_usd == Decimal("9.5")
    assert schedule.requested == [{"xyz:GOLD"}]
    assert [metric.copy_cost_usd for metric in both] == [Decimal("9.5"), Decimal("10.9")]
