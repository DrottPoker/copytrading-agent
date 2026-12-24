from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    DiscoveryWalletCandidate,
    PaperPosition,
    PaperTradingAccount,
    SourceTrade,
    WalletFill,
    WalletScore,
    WatchedWallet,
)
from app.integrations.hyperliquid_client import HyperliquidClient
from app.schemas.analytics import (
    AnalyticsBucket,
    AnalyticsCoinPerformanceRow,
    AnalyticsDiscoverySourceRow,
    AnalyticsFreshness,
    AnalyticsOverview,
    AnalyticsPeriod,
    AnalyticsResponse,
    AnalyticsScope,
    AnalyticsScopeAccount,
    AnalyticsScoreAverages,
    AnalyticsSourcePerformanceRow,
    AnalyticsWalletRow,
    DrawdownLevel,
)
from app.services.paper_analytics_service import analytics_period_since, load_paper_analytics
from app.services.paper_experiments import account_experiment_rules
from app.services.paper_trading_service import (
    SUMMARY_MARKET_PRICE_CACHE,
    load_open_position_market_prices,
    paper_experiment_read,
)

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
MS_PER_HOUR = Decimal(60 * 60 * 1000)
DEFAULT_ANALYTICS_PERIOD: AnalyticsPeriod = "reset"
# A wallet counts as unpolled once three pool import rounds passed without a
# complete read of its fills.
POLL_STALE_ROUNDS = 3
# Current drawdown statuses by bucket label. The status says whether the
# drawdown could be read, not how deep it is.
DRAWDOWN_DATA_BUCKETS = (
    ("ok", "available"),
    ("unavailable", "unavailable"),
    ("zero_equity", "zero_equity"),
    ("disabled", "disabled"),
)


async def get_analytics(
    session: AsyncSession,
    *,
    settings: Settings,
    account_key: str | None = None,
    period: AnalyticsPeriod = DEFAULT_ANALYTICS_PERIOD,
    client: HyperliquidClient | None = None,
    include_market_prices: bool = True,
) -> AnalyticsResponse:
    """Pool and scoring analytics, and paper analytics for one account and period.

    Without a known `account_key` the paper sections describe the oldest account, which is
    also the first one the trading page lists.
    """

    generated_at = datetime.now(UTC)
    cutoff_30d_ms = int((generated_at - timedelta(days=30)).timestamp() * 1000)

    overview = await load_overview(session)
    score_averages = await load_score_averages(session)
    score_buckets = await load_score_buckets(session)
    drawdown_status_buckets = await load_drawdown_status_buckets(session)
    opportunity_wallets = await load_opportunity_wallets(session, settings=settings)
    risk_watchlist = await load_risk_watchlist(session, settings=settings)
    source_performance = await load_source_performance(session, cutoff_ms=cutoff_30d_ms)
    coin_performance = await load_coin_performance(session, cutoff_ms=cutoff_30d_ms)
    freshness = await load_freshness(session, settings=settings, generated_at=generated_at)

    accounts = list(
        await session.scalars(
            select(PaperTradingAccount)
            .where(PaperTradingAccount.archived_at.is_(None))
            .order_by(PaperTradingAccount.created_at.asc(), PaperTradingAccount.key.asc())
        )
    )
    account = next((item for item in accounts if item.key == account_key), None)
    if account is None and accounts:
        account = accounts[0]
    since = (
        analytics_period_since(account, period, now=generated_at) if account is not None else None
    )

    async def load_mark_prices(positions: list[PaperPosition]) -> dict[str, Decimal]:
        if not include_market_prices:
            return {}
        if client is not None:
            return await load_open_position_market_prices(
                client=client,
                positions=positions,
                price_cache=SUMMARY_MARKET_PRICE_CACHE,
            )
        async with HyperliquidClient(settings) as hyperliquid_client:
            return await load_open_position_market_prices(
                client=hyperliquid_client,
                positions=positions,
                price_cache=SUMMARY_MARKET_PRICE_CACHE,
            )

    paper = (
        await load_paper_analytics(
            session,
            account=account,
            period=period,
            since=since,
            load_mark_prices=load_mark_prices,
        )
        if account is not None
        else None
    )

    return AnalyticsResponse(
        overview=overview,
        score_averages=score_averages,
        score_buckets=score_buckets,
        drawdown_status_buckets=drawdown_status_buckets,
        opportunity_wallets=opportunity_wallets,
        risk_watchlist=risk_watchlist,
        source_performance=source_performance,
        coin_performance=coin_performance,
        scope=AnalyticsScope(
            account_key=account.key if account is not None else None,
            period=period,
            since=since,
            accounts=[
                AnalyticsScopeAccount(
                    key=item.key,
                    label=item.label,
                    balance_reset_at=item.balance_reset_at,
                    policy_started_at=item.policy_started_at,
                    experiment=paper_experiment_read(account_experiment_rules(item)),
                )
                for item in accounts
            ],
        ),
        paper=paper,
        freshness=freshness,
    )


async def load_overview(session: AsyncSession) -> AnalyticsOverview:
    wallet_row = (
        (
            await session.execute(
                select(
                    func.count(WatchedWallet.id).label("pool_wallet_count"),
                    func.count(WatchedWallet.id)
                    .filter(WatchedWallet.enabled.is_(True))
                    .label("enabled_wallet_count"),
                )
            )
        )
        .mappings()
        .one()
    )
    score_row = (
        (
            await session.execute(
                select(
                    func.count(WalletScore.id).label("scored_wallet_count"),
                    func.avg(WalletScore.score).label("average_score"),
                )
            )
        )
        .mappings()
        .one()
    )
    enabled_wallet_count = int(wallet_row["enabled_wallet_count"] or 0)
    scored_wallet_count = int(score_row["scored_wallet_count"] or 0)

    return AnalyticsOverview(
        pool_wallet_count=int(wallet_row["pool_wallet_count"] or 0),
        enabled_wallet_count=enabled_wallet_count,
        scored_wallet_count=scored_wallet_count,
        scoring_coverage_pct=ratio(scored_wallet_count, enabled_wallet_count),
        average_score=decimal_or_none(score_row["average_score"]),
    )


async def load_score_averages(session: AsyncSession) -> AnalyticsScoreAverages:
    row = (
        (
            await session.execute(
                select(
                    func.avg(WalletScore.score).label("score"),
                    func.avg(WalletScore.pnl_score).label("profitability_score"),
                    func.avg(WalletScore.consistency_score).label("consistency_score"),
                    func.avg(WalletScore.risk_score).label("risk_score"),
                    func.avg(WalletScore.copyability_score).label("copyability_score"),
                    func.avg(WalletScore.recency_score).label("recency_score"),
                    func.avg(WalletScore.penalty_score).label("penalty_score"),
                ).where(WalletScore.score > ZERO)
            )
        )
        .mappings()
        .one()
    )
    return AnalyticsScoreAverages(
        score=decimal_or_none(row["score"]),
        profitability_score=decimal_or_none(row["profitability_score"]),
        consistency_score=decimal_or_none(row["consistency_score"]),
        risk_score=decimal_or_none(row["risk_score"]),
        copyability_score=decimal_or_none(row["copyability_score"]),
        recency_score=decimal_or_none(row["recency_score"]),
        penalty_score=decimal_or_none(row["penalty_score"]),
    )


async def load_score_buckets(session: AsyncSession) -> list[AnalyticsBucket]:
    bucket_expr = case(
        (WalletScore.score >= Decimal("90"), "90-100"),
        (WalletScore.score >= Decimal("80"), "80-89"),
        (WalletScore.score >= Decimal("70"), "70-79"),
        (WalletScore.score >= Decimal("60"), "60-69"),
        (WalletScore.score > ZERO, "1-59"),
        else_="0",
    ).label("bucket")
    rows = (
        (
            await session.execute(
                select(bucket_expr, func.count(WalletScore.id).label("count"))
                .group_by(bucket_expr)
                .order_by(bucket_expr)
            )
        )
        .mappings()
        .all()
    )
    order = ["90-100", "80-89", "70-79", "60-69", "1-59", "0"]
    counts = {str(row["bucket"]): int(row["count"] or 0) for row in rows}
    total = sum(counts.values())
    return [
        AnalyticsBucket(
            label=label,
            count=counts.get(label, 0),
            pct=ratio(counts.get(label, 0), total),
        )
        for label in order
    ]


async def load_drawdown_status_buckets(session: AsyncSession) -> list[AnalyticsBucket]:
    rows = (
        (
            await session.execute(
                select(
                    WalletScore.current_drawdown_status.label("status"),
                    func.count(WalletScore.id).label("count"),
                ).group_by(WalletScore.current_drawdown_status)
            )
        )
        .mappings()
        .all()
    )
    counts = {str(row["status"]): int(row["count"] or 0) for row in rows}
    total = sum(counts.values())
    return [
        AnalyticsBucket(
            label=label,
            count=counts.get(status, 0),
            pct=ratio(counts.get(status, 0), total),
        )
        for status, label in DRAWDOWN_DATA_BUCKETS
    ]


async def load_opportunity_wallets(
    session: AsyncSession,
    *,
    settings: Settings,
) -> list[AnalyticsWalletRow]:
    ranked = ranked_wallet_scores_cte()
    rows = (
        (
            await session.execute(
                select(
                    ranked.c.wallet_address,
                    ranked.c.pool_rank,
                    WatchedWallet.label,
                    WalletScore.score,
                    WalletScore.trade_count,
                    WalletScore.copyable_pnl_usd,
                    WalletScore.win_rate,
                    WalletScore.profit_factor,
                    WalletScore.max_drawdown_pct,
                    WalletScore.current_drawdown_pct,
                    WalletScore.open_position_stress_pct,
                    WalletScore.current_drawdown_status,
                    WatchedWallet.last_seen_fill_at,
                )
                .join(WalletScore, WalletScore.wallet_address == ranked.c.wallet_address)
                .join(WatchedWallet, WatchedWallet.address == ranked.c.wallet_address)
                .where(
                    WatchedWallet.enabled.is_(True),
                    WalletScore.score > ZERO,
                    WalletScore.trade_count >= 5,
                    WalletScore.current_drawdown_status == "ok",
                )
                .order_by(WalletScore.score.desc(), WalletScore.updated_at.desc())
                .limit(12)
            )
        )
        .mappings()
        .all()
    )
    return [wallet_row(row, settings=settings) for row in rows]


async def load_risk_watchlist(
    session: AsyncSession,
    *,
    settings: Settings,
) -> list[AnalyticsWalletRow]:
    ranked = ranked_wallet_scores_cte()
    rows = (
        (
            await session.execute(
                select(
                    ranked.c.wallet_address,
                    ranked.c.pool_rank,
                    WatchedWallet.label,
                    WalletScore.score,
                    WalletScore.trade_count,
                    WalletScore.copyable_pnl_usd,
                    WalletScore.win_rate,
                    WalletScore.profit_factor,
                    WalletScore.max_drawdown_pct,
                    WalletScore.current_drawdown_pct,
                    WalletScore.open_position_stress_pct,
                    WalletScore.current_drawdown_status,
                    WatchedWallet.last_seen_fill_at,
                )
                .join(WalletScore, WalletScore.wallet_address == ranked.c.wallet_address)
                .join(WatchedWallet, WatchedWallet.address == ranked.c.wallet_address)
                .where(
                    WatchedWallet.enabled.is_(True),
                    WalletScore.score > ZERO,
                    or_(
                        WalletScore.current_drawdown_status != "ok",
                        WalletScore.current_drawdown_pct > ZERO,
                        WalletScore.open_position_stress_pct > ZERO,
                        WalletScore.max_drawdown_pct > Decimal("0.10"),
                    ),
                )
                .order_by(
                    case((WalletScore.current_drawdown_status == "ok", 1), else_=0),
                    WalletScore.current_drawdown_pct.desc().nulls_last(),
                    WalletScore.open_position_stress_pct.desc().nulls_last(),
                    WalletScore.max_drawdown_pct.desc().nulls_last(),
                    WalletScore.score.desc(),
                )
                .limit(12)
            )
        )
        .mappings()
        .all()
    )
    return [wallet_row(row, settings=settings) for row in rows]


async def load_source_performance(
    session: AsyncSession,
    *,
    cutoff_ms: int,
) -> list[AnalyticsSourcePerformanceRow]:
    ranked = ranked_wallet_scores_cte()
    rows = (
        (
            await session.execute(
                select(
                    SourceTrade.wallet_address.label("source_wallet"),
                    WatchedWallet.label.label("source_label"),
                    ranked.c.pool_rank,
                    WalletScore.score,
                    func.count(SourceTrade.id).label("closed_trade_count"),
                    func.coalesce(func.sum(SourceTrade.net_pnl_usd), ZERO).label("net_pnl_usd"),
                    func.coalesce(func.sum(SourceTrade.fee_usd), ZERO).label("fee_usd"),
                    func.coalesce(func.sum(SourceTrade.entry_notional_usd), ZERO).label(
                        "entry_notional_usd"
                    ),
                    func.sum(case((SourceTrade.net_pnl_usd > ZERO, 1), else_=0)).label("wins"),
                    func.avg(SourceTrade.duration_ms).label("average_duration_ms"),
                    func.max(SourceTrade.closed_at_ms).label("last_closed_at_ms"),
                )
                .outerjoin(WatchedWallet, WatchedWallet.address == SourceTrade.wallet_address)
                .outerjoin(WalletScore, WalletScore.wallet_address == SourceTrade.wallet_address)
                .outerjoin(ranked, ranked.c.wallet_address == SourceTrade.wallet_address)
                .where(SourceTrade.status == "closed", SourceTrade.closed_at_ms >= cutoff_ms)
                .group_by(
                    SourceTrade.wallet_address,
                    WatchedWallet.label,
                    ranked.c.pool_rank,
                    WalletScore.score,
                )
                .order_by(func.sum(SourceTrade.net_pnl_usd).desc())
                .limit(12)
            )
        )
        .mappings()
        .all()
    )
    return [
        AnalyticsSourcePerformanceRow(
            source_wallet=str(row["source_wallet"]),
            source_label=row["source_label"],
            pool_rank=int_or_none(row["pool_rank"]),
            score=decimal_or_none(row["score"]),
            closed_trade_count=int(row["closed_trade_count"] or 0),
            win_rate=ratio(int(row["wins"] or 0), int(row["closed_trade_count"] or 0)),
            net_pnl_usd=decimal_or_zero(row["net_pnl_usd"]),
            fee_usd=decimal_or_zero(row["fee_usd"]),
            entry_notional_usd=decimal_or_zero(row["entry_notional_usd"]),
            roi_pct=ratio_decimal(
                decimal_or_zero(row["net_pnl_usd"]),
                decimal_or_zero(row["entry_notional_usd"]),
            ),
            average_duration_hours=duration_hours(row["average_duration_ms"]),
            last_closed_at=datetime_from_ms(row["last_closed_at_ms"]),
        )
        for row in rows
    ]


async def load_coin_performance(
    session: AsyncSession,
    *,
    cutoff_ms: int,
) -> list[AnalyticsCoinPerformanceRow]:
    rows = (
        (
            await session.execute(
                select(
                    SourceTrade.coin,
                    func.count(SourceTrade.id).label("closed_trade_count"),
                    func.coalesce(func.sum(SourceTrade.net_pnl_usd), ZERO).label("net_pnl_usd"),
                    func.coalesce(func.sum(SourceTrade.fee_usd), ZERO).label("fee_usd"),
                    func.coalesce(func.sum(SourceTrade.entry_notional_usd), ZERO).label(
                        "entry_notional_usd"
                    ),
                    func.sum(case((SourceTrade.net_pnl_usd > ZERO, 1), else_=0)).label("wins"),
                    func.avg(SourceTrade.duration_ms).label("average_duration_ms"),
                )
                .where(SourceTrade.status == "closed", SourceTrade.closed_at_ms >= cutoff_ms)
                .group_by(SourceTrade.coin)
                .order_by(
                    func.count(SourceTrade.id).desc(), func.sum(SourceTrade.net_pnl_usd).desc()
                )
                .limit(14)
            )
        )
        .mappings()
        .all()
    )
    return [
        AnalyticsCoinPerformanceRow(
            coin=str(row["coin"]),
            closed_trade_count=int(row["closed_trade_count"] or 0),
            win_rate=ratio(int(row["wins"] or 0), int(row["closed_trade_count"] or 0)),
            net_pnl_usd=decimal_or_zero(row["net_pnl_usd"]),
            fee_usd=decimal_or_zero(row["fee_usd"]),
            entry_notional_usd=decimal_or_zero(row["entry_notional_usd"]),
            roi_pct=ratio_decimal(
                decimal_or_zero(row["net_pnl_usd"]),
                decimal_or_zero(row["entry_notional_usd"]),
            ),
            average_duration_hours=duration_hours(row["average_duration_ms"]),
        )
        for row in rows
    ]


# Most wallets that leave the pool do so within days, so a source is judged by the
# wallets that outlast this, not by how many it gets admitted.
DURABLE_WALLET_DAYS = 7


async def load_discovery_sources(session: AsyncSession) -> list[AnalyticsDiscoverySourceRow]:
    """The discovery funnel per candidate source, for the Overview and Discovery pages."""

    # A readmitted wallet has a new candidate row, so the row describes its last stay.
    admitted_at = DiscoveryWalletCandidate.last_backfilled_at
    durable_at = admitted_at + timedelta(days=DURABLE_WALLET_DAYS)
    in_pool_until = func.coalesce(WatchedWallet.archived_at, func.now())
    admitted = and_(
        DiscoveryWalletCandidate.status == "promoted",
        WatchedWallet.address.is_not(None),
    )
    durable = func.count(DiscoveryWalletCandidate.id).filter(admitted, in_pool_until >= durable_at)
    rows = (
        (
            await session.execute(
                select(
                    DiscoveryWalletCandidate.source,
                    func.count(DiscoveryWalletCandidate.id).label("total"),
                    func.count(DiscoveryWalletCandidate.id)
                    .filter(DiscoveryWalletCandidate.status == "discovered")
                    .label("discovered"),
                    func.count(DiscoveryWalletCandidate.id)
                    .filter(DiscoveryWalletCandidate.status == "accepted")
                    .label("accepted"),
                    func.count(DiscoveryWalletCandidate.id)
                    .filter(DiscoveryWalletCandidate.status == "rejected")
                    .label("rejected"),
                    func.count(DiscoveryWalletCandidate.id)
                    .filter(DiscoveryWalletCandidate.status == "promoted")
                    .label("promoted"),
                    func.count(DiscoveryWalletCandidate.id)
                    .filter(DiscoveryWalletCandidate.backfill_status == "succeeded")
                    .label("backfill_succeeded"),
                    durable.label("durable"),
                    func.count(DiscoveryWalletCandidate.id)
                    .filter(
                        admitted,
                        WatchedWallet.archived_at.is_(None),
                        in_pool_until < durable_at,
                    )
                    .label("undecided"),
                    func.avg(DiscoveryWalletCandidate.source_account_value_usd).label(
                        "average_account_value_usd"
                    ),
                    func.max(DiscoveryWalletCandidate.last_seen_at).label("last_seen_at"),
                )
                .outerjoin(
                    WatchedWallet,
                    WatchedWallet.address == DiscoveryWalletCandidate.wallet_address,
                )
                .group_by(DiscoveryWalletCandidate.source)
                .order_by(durable.desc(), DiscoveryWalletCandidate.source)
            )
        )
        .mappings()
        .all()
    )
    return [
        AnalyticsDiscoverySourceRow(
            source=str(row["source"]),
            total=int(row["total"] or 0),
            discovered=int(row["discovered"] or 0),
            accepted=int(row["accepted"] or 0),
            rejected=int(row["rejected"] or 0),
            promoted=int(row["promoted"] or 0),
            backfill_succeeded=int(row["backfill_succeeded"] or 0),
            durable=int(row["durable"] or 0),
            undecided=int(row["undecided"] or 0),
            average_account_value_usd=decimal_or_none(row["average_account_value_usd"]),
            last_seen_at=row["last_seen_at"],
        )
        for row in rows
    ]


async def load_freshness(
    session: AsyncSession,
    *,
    settings: Settings,
    generated_at: datetime,
) -> AnalyticsFreshness:
    quiet_cutoff = generated_at - timedelta(hours=24)
    poll_stale_after_seconds = POLL_STALE_ROUNDS * max(
        settings.pool_fill_import_interval_seconds,
        settings.pool_fill_import_min_wallet_interval_seconds,
    )
    poll_cutoff = generated_at - timedelta(seconds=poll_stale_after_seconds)
    latest_wallet_fill_at = await session.scalar(select(func.max(WalletFill.received_at)))
    latest_scoring_at = await session.scalar(select(func.max(WalletScore.updated_at)))
    wallet_row = (
        (
            await session.execute(
                select(
                    func.max(WatchedWallet.last_polled_at).label("latest_wallet_poll_at"),
                    func.count(WatchedWallet.id)
                    .filter(
                        or_(
                            WatchedWallet.last_polled_at.is_(None),
                            WatchedWallet.last_polled_at < poll_cutoff,
                        )
                    )
                    .label("unpolled_enabled_wallet_count"),
                    func.count(WatchedWallet.id)
                    .filter(
                        or_(
                            WatchedWallet.last_seen_fill_at.is_(None),
                            WatchedWallet.last_seen_fill_at < quiet_cutoff,
                        )
                    )
                    .label("quiet_enabled_wallet_count"),
                ).where(WatchedWallet.enabled.is_(True))
            )
        )
        .mappings()
        .one()
    )
    current_drawdown_unavailable_count = int(
        await session.scalar(
            select(func.count(WalletScore.id)).where(
                WalletScore.current_drawdown_status.in_(["unavailable", "zero_equity"])
            )
        )
        or 0
    )
    return AnalyticsFreshness(
        latest_wallet_fill_at=latest_wallet_fill_at,
        latest_scoring_at=latest_scoring_at,
        latest_wallet_poll_at=wallet_row["latest_wallet_poll_at"],
        unpolled_enabled_wallet_count=int(wallet_row["unpolled_enabled_wallet_count"] or 0),
        poll_stale_after_seconds=poll_stale_after_seconds,
        quiet_enabled_wallet_count=int(wallet_row["quiet_enabled_wallet_count"] or 0),
        current_drawdown_unavailable_count=current_drawdown_unavailable_count,
        generated_at=generated_at,
    )


def ranked_wallet_scores_cte() -> Any:
    return (
        select(
            WalletScore.wallet_address,
            func.row_number()
            .over(
                order_by=(
                    WalletScore.score.desc(),
                    WalletScore.updated_at.desc(),
                    WalletScore.wallet_address.asc(),
                )
            )
            .label("pool_rank"),
        )
        .where(WalletScore.score > ZERO)
        .cte("analytics_ranked_wallet_scores")
    )


def current_drawdown_level(
    status: str | None,
    drawdown_pct: Decimal | None,
    *,
    settings: Settings,
) -> DrawdownLevel:
    """How deep the current drawdown is by the scoring thresholds, or why it is unknown."""

    if status == "zero_equity":
        return "zero_equity"
    if status == "disabled":
        return "disabled"
    if status != "ok" or drawdown_pct is None:
        return "unavailable"
    if drawdown_pct >= settings.scoring_current_drawdown_score_cap_start_ratio:
        return "capped"
    if drawdown_pct >= settings.scoring_current_drawdown_penalty_start_ratio:
        return "penalized"
    return "low"


def wallet_row(row: Any, *, settings: Settings) -> AnalyticsWalletRow:
    current_drawdown_pct = decimal_or_none(row["current_drawdown_pct"])
    current_drawdown_status = str(row["current_drawdown_status"] or "unknown")
    return AnalyticsWalletRow(
        wallet_address=str(row["wallet_address"]),
        label=row["label"],
        pool_rank=int_or_none(row["pool_rank"]),
        score=decimal_or_none(row["score"]),
        trade_count=int(row["trade_count"] or 0),
        copyable_pnl_usd=decimal_or_zero(row["copyable_pnl_usd"]),
        win_rate=decimal_or_none(row["win_rate"]),
        profit_factor=decimal_or_none(row["profit_factor"]),
        max_drawdown_pct=decimal_or_none(row["max_drawdown_pct"]),
        current_drawdown_pct=current_drawdown_pct,
        margin_stress_pct=decimal_or_none(row["open_position_stress_pct"]),
        current_drawdown_status=current_drawdown_status,
        current_drawdown_level=current_drawdown_level(
            current_drawdown_status,
            current_drawdown_pct,
            settings=settings,
        ),
        last_seen_fill_at=row["last_seen_fill_at"],
    )


def ratio(numerator: int, denominator: int) -> Decimal | None:
    if denominator <= 0:
        return None
    return Decimal(numerator) / Decimal(denominator)


def ratio_decimal(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator <= ZERO:
        return None
    return numerator / denominator


def duration_hours(value: Any) -> Decimal | None:
    parsed = decimal_or_none(value)
    if parsed is None:
        return None
    return parsed / MS_PER_HOUR


def datetime_from_ms(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except TypeError, ValueError:
        return None
    if parsed <= 0:
        return None
    return datetime.fromtimestamp(parsed / 1000, tz=UTC)


def decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def decimal_or_zero(value: Any) -> Decimal:
    return decimal_or_none(value) or ZERO


def int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)
