import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models import TradingAccount, WalletScore, WalletScoreSnapshot, WatchedWallet
from app.integrations.hyperliquid_client import HyperliquidClient
from app.schemas.score import (
    WalletScoreComponentDetail,
    WalletScoreDetailItem,
    WalletScoreDetailResponse,
    WalletScoreListResponse,
    WalletScorePenaltyItem,
    WalletScoreRunResponse,
)
from app.schemas.wallet import normalize_wallet_address
from app.services.decision_history import append_score_run, holding_evidence
from app.services.hyperliquid_account_mode import normalize_user_abstraction
from app.services.job_lock_service import job_lock
from app.services.live_order_submission import live_copy_allocation_equity
from app.services.market_fees import (
    MarketFeeSchedule,
    MarketFeeTerms,
    load_market_fee_terms,
    paper_fee_usd,
)
from app.services.operation_status_service import (
    OperationCanceledError,
    mark_operation_canceled,
    mark_operation_failed,
    mark_operation_progress,
    mark_operation_started,
    mark_operation_succeeded,
    new_operation_run_id,
    raise_if_operation_cancellation_requested,
)
from app.services.source_holding import source_typical_hold_hours
from app.services.source_trade_reconstruction_service import (
    ReconstructedWalletTrades,
    load_materialized_wallet_trades,
    realized_entry_notional_for_trade,
    sync_materialized_source_trades,
)
from app.services.trading_core import copy_allocation_pct
from app.services.wallet_current_state_service import (
    KnownUserAbstraction,
    WalletAccountValueSummary,
    WalletPerpStateSummary,
    fetch_wallet_user_abstraction,
    load_known_wallet_perp_dexes_for_addresses,
    load_wallet_account_value_summary,
    load_wallet_perp_clearinghouse_states,
    summarize_perp_clearinghouse_states,
)
from app.services.wallet_equity_service import (
    WalletEquityMetrics,
    load_wallet_equity_metrics,
    refresh_wallet_equity_metrics,
)

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
BPS = Decimal("10000")
SCORE_QUANT = Decimal("0.01")
RATIO_QUANT = Decimal("0.0001")
CURRENT_DRAWDOWN_WALLET_TIMEOUT_SECONDS = 45
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CachedUserAbstraction:
    value: str | None
    checked_at: datetime


class WalletScoreDetailNotFoundError(Exception):
    pass


@dataclass(frozen=True)
class WalletScoreMetrics:
    wallet_address: str
    fill_count: int
    trade_count: int
    ignored_fill_count: int
    open_trade_count: int
    close_fill_count: int
    unique_coin_count: int
    active_days: int
    total_notional_usd: Decimal
    average_trade_notional_usd: Decimal
    median_trade_notional_usd: Decimal | None
    p25_trade_notional_usd: Decimal | None
    average_fills_per_trade: Decimal | None
    average_trade_roi: Decimal | None
    median_trade_roi: Decimal | None
    total_pnl_usd: Decimal
    total_fee_usd: Decimal
    net_pnl_usd: Decimal
    gross_profit_usd: Decimal
    gross_loss_usd: Decimal
    profitable_trade_count: int
    losing_trade_count: int
    effective_winning_trade_count: Decimal | None
    largest_win_profit_share: Decimal | None
    trade_roi_stddev: Decimal | None
    downside_trade_roi_stddev: Decimal | None
    max_inactive_gap_days: int | None
    liquidation_fill_count: int
    liquidation_event_count: int
    liquidation_trade_count: int
    liquidation_close_fill_count: int
    liquidation_notional_usd: Decimal
    max_coin_notional_usd: Decimal
    max_drawdown_usd: Decimal
    current_perp_equity_usd: Decimal | None
    current_account_value_usd: Decimal | None
    current_unrealized_pnl_usd: Decimal | None
    current_drawdown_pct: Decimal | None
    current_margin_usage_pct: Decimal | None
    current_notional_exposure_pct: Decimal | None
    open_position_stress_pct: Decimal | None
    current_drawdown_status: str
    first_trade_time_ms: int | None
    last_trade_time_ms: int | None
    trades_24h: int
    notional_24h: Decimal
    net_pnl_24h: Decimal
    trades_7d: int
    notional_7d: Decimal
    net_pnl_7d: Decimal
    # Entry notional of closed trades, used to size trades at our copy scale.
    trade_notional_values: tuple[Decimal, ...] = ()
    underwater_add_ratio: Decimal | None = None
    typical_hold_hours: Decimal | None = None
    # "missing" until equity history has been loaded for the wallet.
    equity_status: str = "missing"
    equity_return_pct: Decimal | None = None
    equity_max_drawdown_pct: Decimal | None = None
    equity_average_account_value_usd: Decimal | None = None
    # Our per-source allocation divided by the wallet's equity.
    copy_scale: Decimal | None = None
    copy_allocation_usd: Decimal | None = None
    # Realized entry plus close notional per coin: the trading behind realized PnL.
    traded_notional_by_coin: tuple[tuple[str, Decimal], ...] = ()
    # Taker fees and slippage of copying that trading; None until fee terms are loaded.
    copy_cost_usd: Decimal | None = None
    # The wallet is an active copy source right now.
    copy_source: bool = False

    @property
    def traded_notional_usd(self) -> Decimal:
        return sum((notional for _, notional in self.traded_notional_by_coin), ZERO)

    @property
    def liquidation_count(self) -> int:
        return self.liquidation_event_count


@dataclass(frozen=True)
class WalletScoreBreakdown:
    score: Decimal
    pnl_score: Decimal
    copyability_score: Decimal
    risk_score: Decimal
    consistency_score: Decimal
    recency_score: Decimal
    penalty_score: Decimal
    copyable_pnl_usd: Decimal
    win_rate: Decimal | None
    profit_factor: Decimal | None
    max_drawdown_pct: Decimal | None
    realized_drawdown_pct: Decimal | None
    current_drawdown_pct: Decimal | None
    open_position_stress_pct: Decimal | None
    live_risk_score_cap: Decimal | None
    current_drawdown_status: str
    trade_count: int
    last_24h_score: Decimal | None
    last_7d_score: Decimal | None
    last_30d_score: Decimal | None
    equity_return_pct: Decimal | None = None
    copy_size_ratio: Decimal | None = None
    underwater_add_ratio: Decimal | None = None
    typical_hold_hours: Decimal | None = None
    small_copy_score_cap: Decimal | None = None
    sample_credibility: Decimal = ONE
    cost_coverage_ratio: Decimal | None = None
    cost_coverage_score_cap: Decimal | None = None


@dataclass(frozen=True)
class CopySizeMetrics:
    """How the wallet's closed trades size at our per-source copy allocation."""

    ratio: Decimal | None
    median_copy_notional_usd: Decimal | None
    p25_copy_notional_usd: Decimal | None


@dataclass(frozen=True)
class CopyFit:
    """How well copying a wallet works at our size and cost; None where unknown."""

    copy_size_ratio: Decimal | None
    cost_coverage_ratio: Decimal | None


@dataclass(frozen=True)
class WalletScoreExplanation:
    gross_score: Decimal
    final_score_before_cap: Decimal
    sample_cap: Decimal | None
    component_details: list[WalletScoreComponentDetail]


async def recalculate_wallet_scores(
    session: AsyncSession,
    *,
    settings: Settings | None = None,
    include_disabled: bool = False,
    use_lock: bool = True,
    operation_run_id: str | None = None,
) -> WalletScoreRunResponse:
    if use_lock:
        async with job_lock(session, key="wallet_scoring", ttl_seconds=30 * 60):
            return await recalculate_wallet_scores(
                session,
                settings=settings,
                include_disabled=include_disabled,
                use_lock=False,
                operation_run_id=operation_run_id,
            )

    resolved_settings = settings or get_settings()
    resolved_run_id = operation_run_id or new_operation_run_id()
    payload = {
        "runId": resolved_run_id,
        "windowDays": resolved_settings.scoring_window_days,
        "includeDisabled": include_disabled,
        "stage": "historical_metrics",
        "stageLabel": "Historical metrics",
        "stageDetail": "Aggregating fills and reconstructed source trades.",
        "progressPercent": 5,
    }
    await mark_operation_started(session, key="wallet_scoring", payload=payload)
    try:
        await raise_if_operation_cancellation_requested(
            session,
            key="wallet_scoring",
            run_id=resolved_run_id,
        )
        result = await _recalculate_wallet_scores(
            session,
            settings=resolved_settings,
            include_disabled=include_disabled,
            operation_run_id=resolved_run_id,
        )
        await raise_if_operation_cancellation_requested(
            session,
            key="wallet_scoring",
            run_id=resolved_run_id,
        )
    except OperationCanceledError:
        await session.rollback()
        await mark_operation_canceled(
            session,
            key="wallet_scoring",
            run_id=resolved_run_id,
        )
        raise
    except asyncio.CancelledError:
        await session.rollback()
        await mark_operation_failed(
            session,
            key="wallet_scoring",
            error="Wallet scoring was interrupted before completion.",
            payload={
                **payload,
                "stage": "interrupted",
                "stageLabel": "Interrupted",
                "stageDetail": "The scoring task stopped before scores were persisted.",
            },
        )
        raise
    except Exception as exc:
        await session.rollback()
        await mark_operation_failed(
            session,
            key="wallet_scoring",
            error=str(exc) or exc.__class__.__name__,
            payload={
                **payload,
                "stage": "failed",
                "stageLabel": "Failed",
                "stageDetail": str(exc) or exc.__class__.__name__,
            },
        )
        raise

    await mark_operation_succeeded(
        session,
        key="wallet_scoring",
        payload={
            **payload,
            "stage": "completed",
            "stageLabel": "Completed",
            "stageDetail": f"Persisted {result.scored_wallets} wallet scores.",
            "progressPercent": 100,
            "totalWallets": result.total_wallets,
            "scoredWallets": result.scored_wallets,
            "skippedWallets": result.skipped_wallets,
            "minFills": result.min_fills,
            "minTrades": result.min_trades,
        },
    )
    return result


async def _recalculate_wallet_scores(
    session: AsyncSession,
    *,
    settings: Settings | None = None,
    include_disabled: bool = False,
    operation_run_id: str,
) -> WalletScoreRunResponse:
    resolved_settings = settings or get_settings()
    now = datetime.now(UTC)
    captured_fees: dict[str, MarketFeeTerms] | None = (
        {} if resolved_settings.decision_history_enabled else None
    )
    holdings: dict[str, dict[str, Any]] = {}
    metrics = await load_wallet_score_metrics(
        session,
        captured_fees=captured_fees,
        captured_holdings=holdings if captured_fees is not None else None,
        settings=resolved_settings,
        now=now,
        include_disabled=include_disabled,
        report_progress=True,
        operation_run_id=operation_run_id,
    )
    await raise_if_operation_cancellation_requested(
        session,
        key="wallet_scoring",
        run_id=operation_run_id,
    )

    await mark_operation_progress(
        session,
        key="wallet_scoring",
        payload={
            "windowDays": resolved_settings.scoring_window_days,
            "includeDisabled": include_disabled,
            "stage": "persisting_scores",
            "stageLabel": "Persisting scores",
            "stageDetail": f"Writing {len(metrics)} wallet scores.",
            "progressPercent": 95,
        },
    )

    records: list[dict[str, Any]] = []
    snapshot_records: list[dict[str, Any]] = []
    for index, metric in enumerate(metrics):
        if index % 50 == 0:
            await raise_if_operation_cancellation_requested(
                session,
                key="wallet_scoring",
                run_id=operation_run_id,
            )
        breakdown = calculate_wallet_score(metric, settings=resolved_settings, now=now)
        records.append(
            {
                "wallet_address": metric.wallet_address,
                "score": breakdown.score,
                "pnl_score": breakdown.pnl_score,
                "copyability_score": breakdown.copyability_score,
                "risk_score": breakdown.risk_score,
                "consistency_score": breakdown.consistency_score,
                "recency_score": breakdown.recency_score,
                "penalty_score": breakdown.penalty_score,
                "copyable_pnl_usd": breakdown.copyable_pnl_usd,
                "win_rate": breakdown.win_rate,
                "profit_factor": breakdown.profit_factor,
                "max_drawdown_pct": breakdown.max_drawdown_pct,
                "realized_drawdown_pct": breakdown.realized_drawdown_pct,
                "equity_return_pct": breakdown.equity_return_pct,
                "copy_size_ratio": breakdown.copy_size_ratio,
                "underwater_add_ratio": breakdown.underwater_add_ratio,
                "typical_hold_hours": breakdown.typical_hold_hours,
                "cost_coverage_ratio": breakdown.cost_coverage_ratio,
                "current_drawdown_pct": breakdown.current_drawdown_pct,
                "open_position_stress_pct": breakdown.open_position_stress_pct,
                "current_drawdown_status": breakdown.current_drawdown_status,
                "trade_count": breakdown.trade_count,
                "last_24h_score": breakdown.last_24h_score,
                "last_7d_score": breakdown.last_7d_score,
                "last_30d_score": breakdown.last_30d_score,
            }
        )
        snapshot_records.append(
            score_snapshot_record(metric, breakdown=breakdown, snapshot_date=now.date())
        )

    await raise_if_operation_cancellation_requested(
        session,
        key="wallet_scoring",
        run_id=operation_run_id,
    )
    history_run_id = None
    if captured_fees is not None:
        history_run_id = await append_score_run(
            session,
            settings=resolved_settings,
            operation_id=operation_run_id,
            cutoff=now,
            metrics=metrics,
            scores=records,
            fee_terms=captured_fees,
            holdings=holdings,
            include_disabled=include_disabled,
        )
    if records:
        for record in records:
            record["history_run_id"] = history_run_id
        stmt = insert(WalletScore).values(records)
        update_columns = {
            key: getattr(stmt.excluded, key) for key in records[0] if key != "wallet_address"
        }
        update_columns["updated_at"] = func.now()
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["wallet_address"],
                set_=update_columns,
            )
        )
    await upsert_score_snapshots(session, records=snapshot_records)
    await session.execute(
        delete(WalletScore).where(
            ~select(WatchedWallet.address)
            .where(WatchedWallet.address == WalletScore.wallet_address)
            .exists()
        )
    )
    await raise_if_operation_cancellation_requested(
        session,
        key="wallet_scoring",
        run_id=operation_run_id,
    )
    await session.commit()

    return WalletScoreRunResponse(
        total_wallets=len(metrics),
        scored_wallets=len(records),
        skipped_wallets=0,
        window_days=resolved_settings.scoring_window_days,
        min_fills=resolved_settings.scoring_min_fills,
        min_trades=resolved_settings.scoring_min_trades,
        updated_at=now,
    )


def score_snapshot_record(
    metric: WalletScoreMetrics,
    *,
    breakdown: WalletScoreBreakdown,
    snapshot_date: date,
) -> dict[str, Any]:
    """Point-in-time score inputs a later backtest can rank and evaluate."""

    def text_value(value: Decimal | None) -> str | None:
        return str(value) if value is not None else None

    return {
        "wallet_address": metric.wallet_address,
        "snapshot_date": snapshot_date,
        "score": breakdown.score,
        "score_payload": {
            "pnlScore": str(breakdown.pnl_score),
            "consistencyScore": str(breakdown.consistency_score),
            "riskScore": str(breakdown.risk_score),
            "copyabilityScore": str(breakdown.copyability_score),
            "recencyScore": str(breakdown.recency_score),
            "penaltyScore": str(breakdown.penalty_score),
            "tradeCount": breakdown.trade_count,
            "equityStatus": metric.equity_status,
            "equityReturnPct": text_value(metric.equity_return_pct),
            "equityMaxDrawdownPct": text_value(metric.equity_max_drawdown_pct),
            "currentAccountValueUsd": text_value(metric.current_account_value_usd),
            "accountValueUsd": text_value(
                metric.equity_average_account_value_usd or metric.current_account_value_usd
            ),
            "copySizeRatio": text_value(breakdown.copy_size_ratio),
            "underwaterAddRatio": text_value(breakdown.underwater_add_ratio),
            "typicalHoldHours": text_value(breakdown.typical_hold_hours),
            "costCoverageRatio": text_value(breakdown.cost_coverage_ratio),
        },
    }


async def upsert_score_snapshots(
    session: AsyncSession,
    *,
    records: list[dict[str, Any]],
) -> None:
    """Keep one snapshot per wallet and day, holding the day's latest score."""

    for start in range(0, len(records), 500):
        batch = records[start : start + 500]
        stmt = insert(WalletScoreSnapshot).values(
            [dict(row, updated_at=func.clock_timestamp()) for row in batch]
        )
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="ux_wallet_score_snapshots_wallet_date",
                set_={
                    "score": stmt.excluded.score,
                    "score_payload": stmt.excluded.score_payload,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
        )


async def list_wallet_scores(
    session: AsyncSession,
    *,
    limit: int = 100,
    offset: int = 0,
) -> WalletScoreListResponse:
    total = await session.scalar(
        select(func.count())
        .select_from(WalletScore)
        .join(WatchedWallet, WatchedWallet.address == WalletScore.wallet_address)
    )
    result = await session.execute(
        select(WalletScore)
        .join(WatchedWallet, WatchedWallet.address == WalletScore.wallet_address)
        .order_by(WalletScore.score.desc(), WalletScore.updated_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return WalletScoreListResponse(
        items=list(result.scalars().all()),
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )


async def get_wallet_score_detail(
    session: AsyncSession,
    *,
    address: str,
    settings: Settings | None = None,
) -> WalletScoreDetailResponse:
    resolved_settings = settings or get_settings()
    normalized_address = normalize_wallet_address(address)
    now = datetime.now(UTC)
    metrics = await load_wallet_score_metrics(
        session,
        settings=resolved_settings,
        now=now,
        include_disabled=True,
        wallet_address=normalized_address,
    )
    if not metrics:
        raise WalletScoreDetailNotFoundError(normalized_address)

    wallet_metrics = metrics[0]
    breakdown = calculate_wallet_score(
        wallet_metrics,
        settings=resolved_settings,
        now=now,
    )
    penalty_items = calculate_penalty_items(
        metrics=wallet_metrics,
        min_trades=resolved_settings.scoring_min_trades,
        recency_score=breakdown.recency_score,
        settings=resolved_settings,
    )
    explanation = calculate_score_explanation(
        metrics=wallet_metrics,
        breakdown=breakdown,
        settings=resolved_settings,
        now=now,
        penalty_items=penalty_items,
    )

    return WalletScoreDetailResponse(
        wallet_address=wallet_metrics.wallet_address,
        window_days=resolved_settings.scoring_window_days,
        min_trades=resolved_settings.scoring_min_trades,
        fill_count=wallet_metrics.fill_count,
        trade_count=wallet_metrics.trade_count,
        ignored_fill_count=wallet_metrics.ignored_fill_count,
        open_trade_count=wallet_metrics.open_trade_count,
        liquidation_count=wallet_metrics.liquidation_event_count,
        liquidation_fill_count=wallet_metrics.liquidation_fill_count,
        liquidation_event_count=wallet_metrics.liquidation_event_count,
        recency_score=breakdown.recency_score,
        net_pnl_usd=wallet_metrics.net_pnl_usd,
        gross_profit_usd=wallet_metrics.gross_profit_usd,
        current_perp_equity_usd=wallet_metrics.current_perp_equity_usd,
        current_account_value_usd=wallet_metrics.current_account_value_usd,
        current_unrealized_pnl_usd=wallet_metrics.current_unrealized_pnl_usd,
        current_margin_usage_pct=wallet_metrics.current_margin_usage_pct,
        current_notional_exposure_pct=wallet_metrics.current_notional_exposure_pct,
        realized_drawdown_pct=breakdown.realized_drawdown_pct,
        max_drawdown_pct=breakdown.max_drawdown_pct,
        equity_return_pct=breakdown.equity_return_pct,
        equity_status=wallet_metrics.equity_status,
        copy_size_ratio=breakdown.copy_size_ratio,
        underwater_add_ratio=breakdown.underwater_add_ratio,
        typical_hold_hours=breakdown.typical_hold_hours,
        small_copy_score_cap=breakdown.small_copy_score_cap,
        cost_coverage_ratio=breakdown.cost_coverage_ratio,
        cost_coverage_score_cap=breakdown.cost_coverage_score_cap,
        sample_credibility=breakdown.sample_credibility,
        current_drawdown_pct=breakdown.current_drawdown_pct,
        open_position_stress_pct=breakdown.open_position_stress_pct,
        live_risk_score_cap=breakdown.live_risk_score_cap,
        current_drawdown_status=breakdown.current_drawdown_status,
        gross_score=explanation.gross_score,
        final_score_before_cap=explanation.final_score_before_cap,
        sample_cap=explanation.sample_cap,
        penalty_score=breakdown.penalty_score,
        penalty_items=penalty_items,
        component_details=explanation.component_details,
    )


async def report_wallet_scoring_progress(
    session: AsyncSession,
    *,
    enabled: bool,
    payload: dict[str, Any],
) -> None:
    if not enabled:
        return
    await mark_operation_progress(
        session,
        key="wallet_scoring",
        payload=payload,
    )


async def load_wallet_score_metrics(
    session: AsyncSession,
    *,
    captured_fees: dict[str, MarketFeeTerms] | None = None,
    captured_holdings: dict[str, dict[str, Any]] | None = None,
    settings: Settings,
    now: datetime,
    include_disabled: bool,
    wallet_address: str | None = None,
    report_progress: bool = False,
    operation_run_id: str | None = None,
) -> list[WalletScoreMetrics]:
    window_start_ms = timestamp_ms(now - timedelta(days=settings.scoring_window_days))
    start_24h_ms = timestamp_ms(now - timedelta(days=1))
    start_7d_ms = timestamp_ms(now - timedelta(days=7))

    result = await session.execute(
        text(
            """
            with target_wallets as (
              select address
              from watched_wallets
              where (:include_disabled or enabled is true)
                and (cast(:wallet_address as text) is not null or archived_at is null)
                and (
                  cast(:wallet_address as text) is null
                  or address = cast(:wallet_address as text)
                )
            ),
            wallet_agg as (
              select
                tw.address as wallet_address,
                count(wf.timestamp_ms) as fill_count,
                min(wf.timestamp_ms) as first_fill_time_ms
              from target_wallets tw
              left join wallet_fills wf
                on wf.wallet_address = tw.address
               and wf.timestamp_ms >= :window_start_ms
              group by tw.address
            ),
            last_activity as (
              select
                tw.address as wallet_address,
                (
                  select max(wf.timestamp_ms)
                  from wallet_fills wf
                  where wf.wallet_address = tw.address
                    and wf.timestamp_ms >= :window_start_ms
                    and not (wf.raw_json ? 'liquidation')
                ) as last_activity_time_ms
              from target_wallets tw
            ),
            liquidation_agg as (
              select
                ordered.wallet_address,
                count(*) as liquidation_fill_count,
                coalesce(sum(ordered.notional_usd), 0) as liquidation_notional_usd,
                coalesce(
                  sum(
                    case
                      when ordered.previous_timestamp_ms is null then 1
                      when ordered.timestamp_ms - ordered.previous_timestamp_ms
                        > :liquidation_event_gap_ms then 1
                      else 0
                    end
                  ),
                  0
                ) as liquidation_event_count
              from (
                select
                  wf.wallet_address,
                  wf.timestamp_ms,
                  coalesce(wf.notional_usd, 0) as notional_usd,
                  lag(wf.timestamp_ms) over (
                    partition by wf.wallet_address
                    order by wf.timestamp_ms, wf.id
                  ) as previous_timestamp_ms
                from wallet_fills wf
                join target_wallets tw on tw.address = wf.wallet_address
                where wf.timestamp_ms >= :window_start_ms
                  and wf.raw_json ? 'liquidation'
              ) ordered
              group by ordered.wallet_address
            )
            select
              wa.*,
              activity.last_activity_time_ms,
              coalesce(la.liquidation_fill_count, 0) as liquidation_fill_count,
              coalesce(la.liquidation_event_count, 0) as liquidation_event_count,
              coalesce(la.liquidation_notional_usd, 0) as liquidation_notional_usd
            from wallet_agg wa
            left join last_activity activity on activity.wallet_address = wa.wallet_address
            left join liquidation_agg la on la.wallet_address = wa.wallet_address
            order by wa.wallet_address
            """
        ),
        {
            "include_disabled": include_disabled,
            "wallet_address": wallet_address,
            "window_start_ms": window_start_ms,
            "liquidation_event_gap_ms": settings.scoring_forced_exit_event_gap_seconds * 1000,
        },
    )

    base_metrics = [base_metrics_from_row(row) for row in result.mappings().all()]
    if operation_run_id is not None:
        await raise_if_operation_cancellation_requested(
            session,
            key="wallet_scoring",
            run_id=operation_run_id,
        )
    await report_wallet_scoring_progress(
        session,
        enabled=report_progress,
        payload={
            "windowDays": settings.scoring_window_days,
            "includeDisabled": include_disabled,
            "stage": "fill_summary",
            "stageLabel": "Fill summary",
            "stageDetail": f"Summarized raw fill activity for {len(base_metrics)} wallets.",
            "progressPercent": 15,
        },
    )
    await report_wallet_scoring_progress(
        session,
        enabled=report_progress,
        payload={
            "windowDays": settings.scoring_window_days,
            "includeDisabled": include_disabled,
            "stage": "source_trade_refresh",
            "stageLabel": "Source trades",
            "stageDetail": "Refreshing materialized trades for changed wallets only.",
            "progressPercent": 20,
        },
    )

    async def cancellation_checkpoint() -> None:
        if operation_run_id is not None:
            await raise_if_operation_cancellation_requested(
                session,
                key="wallet_scoring",
                run_id=operation_run_id,
            )

    async def source_trade_progress(progress: dict[str, Any]) -> None:
        wallet_total = max(int(progress.get("walletTotal") or 0), 1)
        wallet_index = min(max(int(progress.get("walletIndex") or 1), 1), wallet_total)
        processed_fills = max(int(progress.get("processedFills") or 0), 0)
        wallet_fill_count = max(int(progress.get("walletFillCount") or 0), 0)
        wallet_complete = progress.get("walletComplete") is True
        fill_progress = (
            Decimal("1")
            if wallet_complete
            else (
                min(
                    Decimal(processed_fills) / Decimal(wallet_fill_count),
                    Decimal("0.99"),
                )
                if wallet_fill_count > 0
                else Decimal("0")
            )
        )
        completed_progress = Decimal(wallet_index - 1) + fill_progress
        progress_percent = min(
            34,
            20 + int(completed_progress / Decimal(wallet_total) * Decimal(15)),
        )
        if wallet_complete:
            stage_detail = (
                f"Checkpointed wallet {wallet_index}/{wallet_total} "
                f"after {wallet_fill_count:,} stored fills."
            )
        else:
            stage_detail = (
                f"Rebuilding wallet {wallet_index}/{wallet_total}: "
                f"{processed_fills:,} source-trade fills processed."
            )
        await report_wallet_scoring_progress(
            session,
            enabled=report_progress,
            payload={
                "windowDays": settings.scoring_window_days,
                "includeDisabled": include_disabled,
                "stage": "source_trade_refresh",
                "stageLabel": "Source trades",
                "stageDetail": stage_detail,
                "progressPercent": progress_percent,
                "walletIndex": wallet_index,
                "walletTotal": wallet_total,
                "processedFills": processed_fills,
                "walletFillCount": wallet_fill_count,
                "currentWallet": progress.get("walletAddress"),
            },
        )

    await cancellation_checkpoint()
    refreshed_wallets = await sync_materialized_source_trades(
        session,
        include_disabled=include_disabled,
        wallet_address=wallet_address,
        cancellation_checkpoint=cancellation_checkpoint,
        progress_callback=source_trade_progress,
    )
    await cancellation_checkpoint()
    reconstructed_trades = await load_materialized_wallet_trades(
        session,
        window_start_ms=window_start_ms,
        start_24h_ms=start_24h_ms,
        start_7d_ms=start_7d_ms,
        include_disabled=include_disabled,
        wallet_address=wallet_address,
    )
    if captured_holdings is not None:
        cutoff_ms = timestamp_ms(now)
        for address, trades in reconstructed_trades.items():
            captured_holdings[address] = holding_evidence(trades, cutoff_ms)
    reconstructed_metrics = await metrics_with_copy_cost(
        [
            metrics_with_reconstructed_trades(
                metrics,
                reconstructed_trades.get(metrics.wallet_address),
                settings=settings,
                as_of_ms=timestamp_ms(now),
            )
            for metrics in base_metrics
        ],
        settings=settings,
        captured_fees=captured_fees,
    )
    await report_wallet_scoring_progress(
        session,
        enabled=report_progress,
        payload={
            "windowDays": settings.scoring_window_days,
            "includeDisabled": include_disabled,
            "stage": "historical_metrics_complete",
            "stageLabel": "Historical metrics",
            "stageDetail": (
                f"Loaded reconstructed trades; refreshed {refreshed_wallets} changed wallets."
            ),
            "progressPercent": 35,
        },
    )
    enriched_metrics = reconstructed_metrics
    if settings.scoring_equity_enabled:
        enriched_metrics = await metrics_with_equity(
            session,
            metrics=enriched_metrics,
            settings=settings,
            now=now,
            include_disabled=include_disabled,
            report_progress=report_progress,
        )
    if settings.scoring_current_drawdown_enabled:
        enriched_metrics = await metrics_with_current_drawdowns(
            session,
            metrics=enriched_metrics,
            settings=settings,
            include_disabled=include_disabled,
            report_progress=report_progress,
            operation_run_id=operation_run_id,
        )
    reference_equity = await resolve_copy_reference_equity(session, settings=settings)
    copy_sources = await load_copy_source_addresses(session)
    return [
        replace(
            metric_with_copy_scale(
                metric, reference_equity_usd=reference_equity, settings=settings
            ),
            copy_source=metric.wallet_address.lower() in copy_sources,
        )
        for metric in enriched_metrics
    ]


async def load_copy_source_addresses(session: AsyncSession) -> frozenset[str]:
    """The wallets the allocation refresh marks as active copy sources."""

    addresses = await session.scalars(
        select(WatchedWallet.address).where(WatchedWallet.copy_eligibility_started_at.is_not(None))
    )
    return frozenset(str(address).lower() for address in addresses)


async def metrics_with_equity(
    session: AsyncSession,
    *,
    metrics: list[WalletScoreMetrics],
    settings: Settings,
    now: datetime,
    include_disabled: bool = False,
    report_progress: bool = False,
) -> list[WalletScoreMetrics]:
    """Attach equity-curve metrics, refreshing the most important stale wallets first."""

    scorable = [metric for metric in metrics if metric.trade_count > 0]
    if scorable:
        persisted_scores = await load_persisted_scores(
            session,
            addresses=[metric.wallet_address for metric in scorable],
        )
        prioritized = sorted(
            scorable,
            key=lambda metric: (
                -persisted_scores.get(
                    metric.wallet_address,
                    calculate_wallet_score(metric, settings=settings, now=now).score,
                ),
                metric.wallet_address,
            ),
        )
        await report_wallet_scoring_progress(
            session,
            enabled=report_progress,
            payload={
                "windowDays": settings.scoring_window_days,
                "includeDisabled": include_disabled,
                "stage": "equity_history",
                "stageLabel": "Equity history",
                "stageDetail": "Refreshing stale wallet equity curves.",
                "progressPercent": 36,
            },
        )
        try:
            await refresh_wallet_equity_metrics(
                session,
                addresses_by_priority=[metric.wallet_address for metric in prioritized],
                settings=settings,
                now=now,
            )
        except Exception:
            # Stale or missing equity history must never block a scoring run.
            await session.rollback()
            logger.exception("wallet equity history refresh failed")

    equity_by_address = await load_wallet_equity_metrics(
        session,
        addresses=[metric.wallet_address for metric in metrics],
    )
    return [
        metric_with_equity(
            metric,
            equity_by_address[metric.wallet_address][0]
            if metric.wallet_address in equity_by_address
            else None,
        )
        for metric in metrics
    ]


async def load_persisted_scores(
    session: AsyncSession,
    *,
    addresses: list[str],
) -> dict[str, Decimal]:
    if not addresses:
        return {}
    result = await session.execute(
        select(WalletScore.wallet_address, WalletScore.score).where(
            WalletScore.wallet_address.in_(addresses)
        )
    )
    return {str(address): Decimal(score) for address, score in result.all()}


def metric_with_equity(
    metric: WalletScoreMetrics,
    equity: WalletEquityMetrics | None,
) -> WalletScoreMetrics:
    if equity is None:
        return replace(metric, equity_status="missing")
    if not equity.is_ok:
        return replace(metric, equity_status=equity.status)
    return replace(
        metric,
        equity_status="ok",
        equity_return_pct=equity.return_pct,
        equity_max_drawdown_pct=equity.max_drawdown_pct,
        equity_average_account_value_usd=equity.average_account_value_usd,
    )


async def resolve_copy_reference_equity(
    session: AsyncSession,
    *,
    settings: Settings,
) -> Decimal:
    """Copy capital for copyability: the live account when live, else the configured value."""

    if settings.live_trading_enabled:
        result = await session.execute(
            select(TradingAccount).where(
                TradingAccount.account_type == "live",
                TradingAccount.archived_at.is_(None),
                TradingAccount.status.in_(("enabled", "exit_only")),
            )
        )
        live_equity = max(
            (
                live_copy_allocation_equity(account, settings=settings, dex=None)
                for account in result.scalars().all()
            ),
            default=ZERO,
        )
        if live_equity > ZERO:
            return live_equity
    return settings.scoring_copyability_reference_equity_usd


def metric_with_copy_scale(
    metric: WalletScoreMetrics,
    *,
    reference_equity_usd: Decimal,
    settings: Settings,
) -> WalletScoreMetrics:
    allocation_usd = reference_equity_usd * copy_allocation_pct(settings)
    source_equity_usd = (
        metric.equity_average_account_value_usd
        if metric.equity_average_account_value_usd is not None
        and metric.equity_average_account_value_usd > ZERO
        else metric.current_account_value_usd
    )
    copy_scale = (
        allocation_usd / source_equity_usd
        if source_equity_usd is not None and source_equity_usd > ZERO
        else None
    )
    return replace(metric, copy_scale=copy_scale, copy_allocation_usd=allocation_usd)


async def metrics_with_copy_cost(
    metrics: list[WalletScoreMetrics],
    *,
    settings: Settings,
    fee_schedule: MarketFeeSchedule | None = None,
    captured_fees: dict[str, MarketFeeTerms] | None = None,
) -> list[WalletScoreMetrics]:
    """Attach what copying each wallet's realized trades costs, at each market's fee."""

    fee_terms = await load_market_fee_terms(
        {coin for metric in metrics for coin, _ in metric.traded_notional_by_coin},
        settings=settings,
        schedule=fee_schedule,
    )
    if captured_fees is not None:
        captured_fees.update(fee_terms)
    return [
        metric_with_copy_cost(metric, fee_terms=fee_terms, settings=settings) for metric in metrics
    ]


def metric_with_copy_cost(
    metric: WalletScoreMetrics,
    *,
    fee_terms: Mapping[str, MarketFeeTerms],
    settings: Settings,
) -> WalletScoreMetrics:
    """Copy cost of the wallet's realized trading: the taker fee paper and live pay on
    each market, plus the configured slippage, on every dollar entered and closed.

    The cost scales with the traded notional exactly as the wallet's PnL does, so
    the comparison holds at any copy size.
    """

    slippage_rate = settings.scoring_copyability_cost_coverage_slippage_bps / BPS
    copy_cost_usd = sum(
        (
            paper_fee_usd(notional, coin=coin, fee_terms=fee_terms, settings=settings)
            + notional * slippage_rate
            for coin, notional in metric.traded_notional_by_coin
        ),
        ZERO,
    )
    return replace(metric, copy_cost_usd=copy_cost_usd)


async def measure_copy_fit(
    session: AsyncSession,
    *,
    trades: ReconstructedWalletTrades,
    equity: WalletEquityMetrics,
    settings: Settings,
) -> CopyFit:
    """Copy size and cost coverage of a wallet outside the pool, by the score's own steps.

    Discovery judges a candidate on these before it enters the pool, so a wallet
    the score would cap is never admitted. Without readable equity history the
    size stays unknown: scoring then falls back to the live account value.
    """

    metric = metrics_with_reconstructed_trades(
        base_metrics_from_row(
            {
                "wallet_address": trades.wallet_address,
                "fill_count": 0,
                "first_fill_time_ms": None,
                "last_activity_time_ms": None,
                "liquidation_fill_count": 0,
                "liquidation_event_count": 0,
                "liquidation_notional_usd": ZERO,
            }
        ),
        trades,
        settings=settings,
    )
    [metric] = await metrics_with_copy_cost([metric], settings=settings)
    metric = metric_with_copy_scale(
        metric_with_equity(metric, equity),
        reference_equity_usd=await resolve_copy_reference_equity(session, settings=settings),
        settings=settings,
    )
    return CopyFit(
        copy_size_ratio=copy_size_metrics(metric, settings=settings).ratio,
        cost_coverage_ratio=cost_coverage_ratio(metric),
    )


async def metrics_with_current_drawdowns(
    session: AsyncSession,
    *,
    metrics: list[WalletScoreMetrics],
    settings: Settings,
    include_disabled: bool = False,
    report_progress: bool = False,
    operation_run_id: str | None = None,
) -> list[WalletScoreMetrics]:
    scorable_metrics = [metric for metric in metrics if metric.trade_count > 0]
    if not scorable_metrics:
        return metrics

    score_time = datetime.now(UTC)
    prioritized_metrics = sorted(
        scorable_metrics,
        key=lambda metric: (
            -calculate_wallet_score(metric, settings=settings, now=score_time).score,
            metric.wallet_address,
        ),
    )
    addresses = [metric.wallet_address for metric in scorable_metrics]
    known_dexes_by_address = await load_known_wallet_perp_dexes_for_addresses(
        session,
        addresses=addresses,
    )
    cached_abstractions = await load_cached_user_abstractions(session, addresses=addresses)
    abstraction_updates: dict[str, CachedUserAbstraction] = {}
    concurrency = settings.scoring_current_drawdown_concurrency
    timeout_seconds = settings.scoring_current_drawdown_run_timeout_seconds
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    resolved_metrics: dict[str, WalletScoreMetrics] = {}

    async with HyperliquidClient() as client:

        async def load_metric(metric: WalletScoreMetrics) -> WalletScoreMetrics:
            try:
                return await asyncio.wait_for(
                    metric_with_current_drawdown(
                        metric,
                        client=client,
                        known_dexes=known_dexes_by_address.get(metric.wallet_address.lower(), ()),
                        settings=settings,
                        cached_user_abstraction=cached_abstractions.get(metric.wallet_address),
                        user_abstraction_updates=abstraction_updates,
                    ),
                    timeout=min(
                        timeout_seconds,
                        CURRENT_DRAWDOWN_WALLET_TIMEOUT_SECONDS,
                    ),
                )
            except TimeoutError:
                logger.warning(
                    "wallet current drawdown scoring timed out wallet=%s",
                    metric.wallet_address,
                )
                return unavailable_current_drawdown_metric(metric)
            except Exception:
                logger.exception(
                    "wallet current drawdown scoring failed wallet=%s",
                    metric.wallet_address,
                )
                return unavailable_current_drawdown_metric(metric)

        for start in range(0, len(prioritized_metrics), concurrency):
            if operation_run_id is not None:
                await raise_if_operation_cancellation_requested(
                    session,
                    key="wallet_scoring",
                    run_id=operation_run_id,
                )
            remaining_seconds = deadline - asyncio.get_running_loop().time()
            if remaining_seconds <= 0:
                break
            batch = prioritized_metrics[start : start + concurrency]
            tasks = [asyncio.create_task(load_metric(metric)) for metric in batch]
            try:
                done, pending = await asyncio.wait(tasks, timeout=remaining_seconds)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            for task in done:
                metric = task.result()
                resolved_metrics[metric.wallet_address] = metric
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                logger.warning(
                    "wallet current drawdown scoring reached runtime budget "
                    "processed=%s total=%s timeout_seconds=%s",
                    len(resolved_metrics),
                    len(prioritized_metrics),
                    timeout_seconds,
                )
            if operation_run_id is not None:
                await raise_if_operation_cancellation_requested(
                    session,
                    key="wallet_scoring",
                    run_id=operation_run_id,
                )

            processed = len(resolved_metrics)
            try:
                await report_wallet_scoring_progress(
                    session,
                    enabled=report_progress,
                    payload={
                        "windowDays": settings.scoring_window_days,
                        "includeDisabled": include_disabled,
                        "stage": "current_drawdown",
                        "stageLabel": "Live risk",
                        "stageDetail": (
                            f"Checked live current drawdown for {processed} of "
                            f"{len(prioritized_metrics)} wallets."
                        ),
                        "progressPercent": min(
                            90,
                            35 + round(processed / len(prioritized_metrics) * 55),
                        ),
                        "batchIndex": processed,
                        "batchSize": len(prioritized_metrics),
                    },
                )
            except Exception:
                logger.exception("failed to update wallet scoring progress")
            if pending:
                break

    await store_user_abstractions(session, abstraction_updates)
    return [
        (resolved_metrics.get(metric.wallet_address) or unavailable_current_drawdown_metric(metric))
        if metric.trade_count > 0
        else metric
        for metric in metrics
    ]


def unavailable_current_drawdown_metric(metric: WalletScoreMetrics) -> WalletScoreMetrics:
    return replace(
        metric,
        current_perp_equity_usd=None,
        current_account_value_usd=None,
        current_unrealized_pnl_usd=None,
        current_drawdown_pct=None,
        current_margin_usage_pct=None,
        current_notional_exposure_pct=None,
        open_position_stress_pct=None,
        current_drawdown_status="unavailable",
    )


async def metric_with_current_drawdown(
    metric: WalletScoreMetrics,
    *,
    client: HyperliquidClient,
    known_dexes: tuple[str, ...],
    settings: Settings,
    cached_user_abstraction: CachedUserAbstraction | None = None,
    user_abstraction_updates: dict[str, CachedUserAbstraction] | None = None,
) -> WalletScoreMetrics:
    perp_states, errors = await load_wallet_perp_clearinghouse_states(
        client=client,
        address=metric.wallet_address,
        dexes=known_dexes,
    )

    if errors or not perp_states:
        logger.debug(
            "wallet current drawdown scoring skipped wallet=%s errors=%s",
            metric.wallet_address,
            "; ".join(errors) or "Perp state unavailable.",
        )
        return replace(metric, current_drawdown_status="unavailable")

    perp_summary = summarize_perp_clearinghouse_states(perp_states)
    account_value_summary = await scoring_account_value_summary(
        client=client,
        address=metric.wallet_address,
        perp_summary=perp_summary,
        cached=cached_user_abstraction,
        settings=settings,
        updates=user_abstraction_updates,
    )
    if account_value_summary.error is not None:
        logger.debug(
            "wallet current drawdown scoring skipped wallet=%s error=%s",
            metric.wallet_address,
            account_value_summary.error,
        )
        return replace(metric, current_drawdown_status="unavailable")

    account_value = account_value_summary.account_value_usd
    current_drawdown_pct: Decimal | None = ZERO
    current_margin_usage_pct: Decimal | None = ZERO
    current_notional_exposure_pct: Decimal | None = ZERO
    open_position_stress_pct: Decimal | None = ZERO
    current_drawdown_status = "ok"
    if account_value <= ZERO:
        current_drawdown_pct = None
        current_margin_usage_pct = None
        current_notional_exposure_pct = None
        open_position_stress_pct = None
        current_drawdown_status = "zero_equity"
    else:
        if perp_summary.total_unrealized_pnl_usd < ZERO:
            current_drawdown_pct = (
                perp_summary.total_unrealized_pnl_usd.copy_abs() / account_value
            ).quantize(RATIO_QUANT)
        current_margin_usage_pct = (perp_summary.total_margin_used_usd / account_value).quantize(
            RATIO_QUANT
        )
        current_notional_exposure_pct = (
            perp_summary.total_position_notional_usd / account_value
        ).quantize(RATIO_QUANT)
        open_position_stress_pct = calculate_open_position_stress_pct(
            current_drawdown_pct=current_drawdown_pct,
            current_margin_usage_pct=current_margin_usage_pct,
            current_notional_exposure_pct=current_notional_exposure_pct,
            notional_full_ratio=settings.scoring_open_position_stress_notional_full_ratio,
        )

    return replace(
        metric,
        current_perp_equity_usd=perp_summary.account_value_usd,
        current_account_value_usd=account_value,
        current_unrealized_pnl_usd=perp_summary.total_unrealized_pnl_usd,
        current_drawdown_pct=current_drawdown_pct,
        current_margin_usage_pct=current_margin_usage_pct,
        current_notional_exposure_pct=current_notional_exposure_pct,
        open_position_stress_pct=open_position_stress_pct,
        current_drawdown_status=current_drawdown_status,
    )


async def scoring_account_value_summary(
    *,
    client: HyperliquidClient,
    address: str,
    perp_summary: WalletPerpStateSummary,
    cached: CachedUserAbstraction | None,
    settings: Settings,
    updates: dict[str, CachedUserAbstraction] | None,
) -> WalletAccountValueSummary:
    """Account value with the cached account mode while it is fresh.

    A zero account value can mean the mode changed since it was cached, so the
    mode is read again then. A failed read falls back to the cached mode.
    """

    if cached is not None and user_abstraction_is_fresh(cached, settings=settings):
        summary = await load_wallet_account_value_summary(
            client=client,
            address=address,
            perp_summary=perp_summary,
            known_user_abstraction=KnownUserAbstraction(cached.value),
        )
        if summary.account_value_usd > ZERO:
            return summary

    value, error = await fetch_wallet_user_abstraction(client=client, address=address)
    if error is None:
        checked = CachedUserAbstraction(
            value=normalize_user_abstraction(value),
            checked_at=datetime.now(UTC),
        )
        if updates is not None:
            updates[address] = checked
        known = KnownUserAbstraction(checked.value)
    elif cached is not None:
        known = KnownUserAbstraction(cached.value)
    else:
        known = KnownUserAbstraction(None, error=error)
    return await load_wallet_account_value_summary(
        client=client,
        address=address,
        perp_summary=perp_summary,
        known_user_abstraction=known,
    )


def user_abstraction_is_fresh(cached: CachedUserAbstraction, *, settings: Settings) -> bool:
    refresh_hours = settings.scoring_current_drawdown_user_abstraction_refresh_hours
    return refresh_hours > 0 and datetime.now(UTC) - cached.checked_at < timedelta(
        hours=refresh_hours
    )


async def load_cached_user_abstractions(
    session: AsyncSession,
    *,
    addresses: list[str],
) -> dict[str, CachedUserAbstraction]:
    if not addresses:
        return {}
    result = await session.execute(
        select(
            WatchedWallet.address,
            WatchedWallet.user_abstraction,
            WatchedWallet.user_abstraction_checked_at,
        ).where(
            WatchedWallet.address.in_(addresses),
            WatchedWallet.user_abstraction_checked_at.is_not(None),
        )
    )
    return {
        str(address): CachedUserAbstraction(value=value, checked_at=checked_at)
        for address, value, checked_at in result.all()
        if checked_at is not None
    }


async def store_user_abstractions(
    session: AsyncSession,
    abstractions: dict[str, CachedUserAbstraction],
) -> None:
    """Cache the account modes read during a scoring run without risking the run."""

    if not abstractions:
        return
    try:
        async with session.begin_nested():
            await session.execute(
                text(
                    """
                    update watched_wallets
                    set user_abstraction = :user_abstraction,
                        user_abstraction_checked_at = :checked_at
                    where address = :address
                    """
                ),
                [
                    {
                        "address": address,
                        "user_abstraction": cached.value,
                        "checked_at": cached.checked_at,
                    }
                    for address, cached in abstractions.items()
                ],
            )
    except Exception:
        logger.exception("failed to cache wallet account modes")


def calculate_wallet_score(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
    now: datetime,
) -> WalletScoreBreakdown:
    if metrics.trade_count <= 0:
        return WalletScoreBreakdown(
            score=ZERO,
            pnl_score=ZERO,
            copyability_score=ZERO,
            risk_score=ZERO,
            consistency_score=ZERO,
            recency_score=ZERO,
            penalty_score=HUNDRED,
            copyable_pnl_usd=ZERO,
            win_rate=None,
            profit_factor=None,
            max_drawdown_pct=metrics.equity_max_drawdown_pct,
            realized_drawdown_pct=None,
            current_drawdown_pct=metrics.current_drawdown_pct,
            open_position_stress_pct=metrics.open_position_stress_pct,
            live_risk_score_cap=None,
            current_drawdown_status=metrics.current_drawdown_status,
            trade_count=0,
            last_24h_score=ZERO,
            last_7d_score=ZERO,
            last_30d_score=ZERO,
            equity_return_pct=metrics.equity_return_pct,
            sample_credibility=ZERO,
        )

    closed_trade_count = metrics.profitable_trade_count + metrics.losing_trade_count
    win_rate = (
        Decimal(metrics.profitable_trade_count) / Decimal(closed_trade_count)
        if closed_trade_count > 0
        else None
    )
    profit_factor = calculate_profit_factor(metrics.gross_profit_usd, metrics.gross_loss_usd)
    credibility = sample_credibility(metrics.trade_count, settings=settings)
    pnl_score = shrink_score(
        calculate_profitability_score(metrics, settings=settings),
        credibility=credibility,
        settings=settings,
    )
    consistency_score = shrink_score(
        calculate_consistency_score(metrics=metrics, settings=settings),
        credibility=credibility,
        settings=settings,
    )
    risk_score = shrink_score(
        calculate_risk_score(metrics=metrics, settings=settings),
        credibility=credibility,
        settings=settings,
    )
    copy_size = copy_size_metrics(metrics, settings=settings)
    copyability_score = calculate_copyability_score(metrics=metrics, settings=settings)
    recency_score = calculate_recency_score(
        metrics.last_trade_time_ms,
        now=now,
        stale_days=settings.scoring_stale_days,
    )
    penalty_score = calculate_penalty_score(
        metrics=metrics,
        min_trades=settings.scoring_min_trades,
        recency_score=recency_score,
        settings=settings,
    )
    live_risk_score_cap = current_drawdown_score_cap(
        metrics.current_drawdown_pct,
        settings=settings,
    )
    copy_score_cap = small_copy_score_cap(copy_size.ratio, settings=settings)
    coverage = cost_coverage_ratio(metrics)
    coverage_score_cap = cost_coverage_score_cap(
        coverage, copy_source=metrics.copy_source, settings=settings
    )

    weight_sum = score_weight_sum(settings)
    gross_score = (
        pnl_score * settings.scoring_weight_pnl
        + consistency_score * settings.scoring_weight_consistency
        + risk_score * settings.scoring_weight_risk
        + copyability_score * settings.scoring_weight_copyability
        + recency_score * settings.scoring_weight_recency
    ) / weight_sum
    final_score = score_value(gross_score - penalty_score)
    if live_risk_score_cap is not None:
        final_score = min_decimal(final_score, live_risk_score_cap)
    if copy_score_cap is not None:
        final_score = min_decimal(final_score, copy_score_cap)
    if coverage_score_cap is not None:
        final_score = min_decimal(final_score, coverage_score_cap)
    if metrics.trade_count < settings.scoring_min_trades:
        sample_cap = score_sample_cap(
            metrics.trade_count,
            settings.scoring_min_trades,
            max_score=settings.scoring_sample_cap_max_score,
        )
        final_score = min_decimal(final_score, score_value(sample_cap or ZERO))

    return WalletScoreBreakdown(
        score=final_score,
        pnl_score=pnl_score,
        copyability_score=score_value(copyability_score),
        risk_score=risk_score,
        consistency_score=consistency_score,
        recency_score=score_value(recency_score),
        penalty_score=score_value(penalty_score),
        copyable_pnl_usd=metrics.net_pnl_usd,
        win_rate=win_rate.quantize(RATIO_QUANT) if win_rate is not None else None,
        profit_factor=profit_factor.quantize(SCORE_QUANT) if profit_factor is not None else None,
        max_drawdown_pct=metrics.equity_max_drawdown_pct,
        realized_drawdown_pct=realized_drawdown_ratio(metrics).quantize(RATIO_QUANT),
        current_drawdown_pct=metrics.current_drawdown_pct,
        open_position_stress_pct=metrics.open_position_stress_pct,
        live_risk_score_cap=live_risk_score_cap,
        current_drawdown_status=metrics.current_drawdown_status,
        trade_count=metrics.trade_count,
        last_24h_score=calculate_window_score(
            trades=metrics.trades_24h,
            net_pnl_usd=metrics.net_pnl_24h,
            notional_usd=metrics.notional_24h,
            settings=settings,
        ),
        last_7d_score=calculate_window_score(
            trades=metrics.trades_7d,
            net_pnl_usd=metrics.net_pnl_7d,
            notional_usd=metrics.notional_7d,
            settings=settings,
        ),
        last_30d_score=calculate_window_score(
            trades=metrics.trade_count,
            net_pnl_usd=metrics.net_pnl_usd,
            notional_usd=metrics.total_notional_usd,
            settings=settings,
        ),
        equity_return_pct=metrics.equity_return_pct,
        copy_size_ratio=copy_size.ratio,
        underwater_add_ratio=metrics.underwater_add_ratio,
        typical_hold_hours=metrics.typical_hold_hours,
        small_copy_score_cap=copy_score_cap,
        sample_credibility=credibility,
        cost_coverage_ratio=coverage,
        cost_coverage_score_cap=coverage_score_cap,
    )


def sample_credibility(trade_count: int, *, settings: Settings) -> Decimal:
    """Share of full trust in sample-based scores, reaching 1 at the configured trade count."""

    full_trades = max(settings.scoring_shrinkage_full_credibility_trades, 1)
    return min_decimal(Decimal(trade_count) / Decimal(full_trades), ONE).quantize(RATIO_QUANT)


def shrink_score(score: Decimal, *, credibility: Decimal, settings: Settings) -> Decimal:
    """Pull a sample-based score toward the neutral score in proportion to missing trust."""

    neutral = settings.scoring_shrinkage_neutral_score
    return score_value(neutral + credibility * (score - neutral))


def small_copy_score_cap(copy_size_ratio: Decimal | None, *, settings: Settings) -> Decimal | None:
    """Cap wallets whose trades mostly fall below our minimum order at our copy scale.

    Such trades would be rounded up to the minimum order, so the copy would carry
    far more risk than the wallet itself does.
    """

    min_ratio = settings.scoring_copyability_small_copy_min_ratio
    if copy_size_ratio is None or min_ratio <= ZERO or copy_size_ratio >= min_ratio:
        return None
    return score_value(
        copy_size_ratio / min_ratio * settings.scoring_copyability_small_copy_max_score
    )


def cost_coverage_ratio(metrics: WalletScoreMetrics) -> Decimal | None:
    """Gross realized PnL divided by the cost of copying the same trades.

    The PnL is taken before the wallet's own fees: the copy pays its own fees,
    which the cost holds, so the wallet's fees would otherwise count twice. A
    taker wallet earning 0.20% gross and paying 0.09% copies at 0.20% before
    our cost, not at the 0.11% it keeps.
    """

    if metrics.copy_cost_usd is None or metrics.copy_cost_usd <= ZERO:
        return None
    return (metrics.total_pnl_usd / metrics.copy_cost_usd).quantize(RATIO_QUANT)


def cost_coverage_score_cap(
    coverage: Decimal | None,
    *,
    copy_source: bool,
    settings: Settings,
) -> Decimal | None:
    """Cap wallets whose realized edge does not clearly cover the cost of copying it.

    Every copied fill pays a taker fee and slippage, so a wallet that earns little
    more per traded dollar than that leaves its copies nothing. A coverage of zero
    or less, a loss before any cost, caps the score at zero.

    The cap drops a score below the copy minimum in one step. A wallet that is
    already copied therefore keeps its score down to the lower retain ratio, and
    has to reach the minimum again once it has been dropped: a coverage that
    hovers around the minimum would otherwise drop and re-add the source with
    every scoring run.
    """

    min_ratio = settings.scoring_copyability_cost_coverage_min_ratio
    if coverage is None or min_ratio <= ZERO:
        return None
    if coverage >= cost_coverage_threshold(copy_source=copy_source, settings=settings):
        return None
    return score_value(coverage / min_ratio * settings.scoring_copyability_cost_coverage_max_score)


def cost_coverage_threshold(*, copy_source: bool, settings: Settings) -> Decimal:
    """The coverage below which the cap applies: lower for a wallet that is already copied."""

    min_ratio = settings.scoring_copyability_cost_coverage_min_ratio
    if not copy_source:
        return min_ratio
    return min_decimal(min_ratio, settings.scoring_copyability_cost_coverage_retain_ratio)


def calculate_score_explanation(
    *,
    metrics: WalletScoreMetrics,
    breakdown: WalletScoreBreakdown,
    settings: Settings,
    now: datetime,
    penalty_items: list[WalletScorePenaltyItem],
) -> WalletScoreExplanation:
    weight_sum = score_weight_sum(settings)
    weighted_components = [
        score_component_detail(
            key="pnl",
            label="Profitability",
            score=breakdown.pnl_score,
            weight=settings.scoring_weight_pnl,
            weight_sum=weight_sum,
            detail=shrinkage_detail(
                "Profitability scores the wallet's time-weighted equity return and its "
                "average and median realized trade ROI.",
                credibility=breakdown.sample_credibility,
                settings=settings,
            ),
            items=profitability_score_items(metrics, settings=settings),
        ),
        score_component_detail(
            key="consistency",
            label="Consistency",
            score=breakdown.consistency_score,
            weight=settings.scoring_weight_consistency,
            weight_sum=weight_sum,
            detail=shrinkage_detail(
                "Consistency scores repeatability and evenness, not profitability or win rate.",
                credibility=breakdown.sample_credibility,
                settings=settings,
            ),
            items=consistency_score_items(metrics, settings=settings),
        ),
        score_component_detail(
            key="risk",
            label="Risk",
            score=breakdown.risk_score,
            weight=settings.scoring_weight_risk,
            weight_sum=weight_sum,
            detail=shrinkage_detail(
                "Risk starts at 100 and subtracts equity drawdown, averaging down, "
                "live-state, and forced-exit penalties. Severe current drawdown also "
                "caps the final score.",
                credibility=breakdown.sample_credibility,
                settings=settings,
            ),
            items=risk_score_items(metrics, settings=settings),
        ),
        score_component_detail(
            key="copyability",
            label="Copyability",
            score=breakdown.copyability_score,
            weight=settings.scoring_weight_copyability,
            weight_sum=weight_sum,
            detail=(
                "Copyability scores whether the wallet's trades are practical to follow "
                "at our copy size. The final score is capped when most trades fall below "
                "our minimum order, or when the wallet's realized edge does not clearly "
                "cover what copying its trades costs."
            ),
            items=copyability_score_items(metrics, settings=settings),
        ),
        score_component_detail(
            key="recency",
            label="Recency",
            score=breakdown.recency_score,
            weight=settings.scoring_weight_recency,
            weight_sum=weight_sum,
            detail=("Recency decays as the latest non-liquidation trading fill gets older."),
            items=recency_score_items(metrics, now=now, settings=settings),
        ),
    ]
    gross_component_score = sum(
        ((component.weighted_score or ZERO) for component in weighted_components),
        ZERO,
    )
    gross_score = score_value(gross_component_score)
    final_score_before_cap = score_value(gross_score - breakdown.penalty_score)
    sample_cap = score_sample_cap(
        metrics.trade_count,
        settings.scoring_min_trades,
        max_score=settings.scoring_sample_cap_max_score,
    )
    components = [
        *weighted_components,
        WalletScoreComponentDetail(
            key="penalty",
            label="Penalty",
            score=breakdown.penalty_score,
            weight=None,
            weighted_score=None,
            detail="Penalty is subtracted from the weighted component score.",
            items=[
                WalletScoreDetailItem(
                    key=item.key,
                    label=item.label,
                    value=item.value,
                    value_kind="penalty",
                    score=None,
                    weight=None,
                    contribution=item.value,
                    effect="subtract",
                    detail=item.detail,
                )
                for item in penalty_items
            ],
        ),
    ]
    return WalletScoreExplanation(
        gross_score=gross_score,
        final_score_before_cap=final_score_before_cap,
        sample_cap=sample_cap,
        component_details=components,
    )


def shrinkage_detail(text: str, *, credibility: Decimal, settings: Settings) -> str:
    if credibility >= ONE:
        return text
    return (
        f"{text} Pulled toward {settings.scoring_shrinkage_neutral_score} with "
        f"{credibility:.0%} sample credibility; full credibility needs "
        f"{settings.scoring_shrinkage_full_credibility_trades} closed trades."
    )


def profitability_score_items(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> list[WalletScoreDetailItem]:
    equity_return_score = profitability_ratio_score(
        metrics.equity_return_pct or ZERO,
        full_gain=settings.scoring_profitability_equity_return_full_score_at,
    )
    average_trade_roi_score = profitability_ratio_score(
        metrics.average_trade_roi or ZERO,
        full_gain=settings.scoring_profitability_roi_full_score_at,
    )
    median_trade_roi_score = profitability_ratio_score(
        metrics.median_trade_roi or ZERO,
        full_gain=settings.scoring_profitability_roi_full_score_at,
    )
    weight_sum = score_group_weight_sum(
        settings.scoring_profitability_weight_equity_return,
        settings.scoring_profitability_weight_average_trade_roi,
        settings.scoring_profitability_weight_median_trade_roi,
    )
    equity_return_detail = (
        "Time-weighted return on the wallet's equity over the last 30 days from "
        "Hyperliquid portfolio history, including unrealized PnL. Deposits and "
        "withdrawals do not count as returns. Copies are sized from the wallet's "
        "equity, so this is the return a proportional copy follows. 0% or lower "
        "gets zero score, "
        f"{settings.scoring_profitability_equity_return_full_score_at:.0%} reaches full score."
        if metrics.equity_status == "ok"
        else (
            f"Equity history is {metrics.equity_status}, so this input scores zero "
            "until the wallet's portfolio history can be read."
        )
    )
    return [
        detail_item(
            key="equity_return",
            label="Equity return",
            value=metrics.equity_return_pct,
            value_kind="percent",
            score=equity_return_score,
            weight=score_group_weight(
                settings.scoring_profitability_weight_equity_return,
                weight_sum,
            ),
            detail=equity_return_detail,
        ),
        detail_item(
            key="average_trade_roi",
            label="Average trade ROI",
            value=metrics.average_trade_roi,
            value_kind="percent",
            score=average_trade_roi_score,
            weight=score_group_weight(
                settings.scoring_profitability_weight_average_trade_roi,
                weight_sum,
            ),
            detail=(
                "Average per-trade ROI after applying the configured per-trade cap. "
                "This reduces outlier impact from tiny or abnormal trades. "
                "0% or lower gets zero score, "
                f"{settings.scoring_profitability_roi_full_score_at:.2%} reaches full score."
            ),
        ),
        detail_item(
            key="median_trade_roi",
            label="Median trade ROI",
            value=metrics.median_trade_roi,
            value_kind="percent",
            score=median_trade_roi_score,
            weight=score_group_weight(
                settings.scoring_profitability_weight_median_trade_roi,
                weight_sum,
            ),
            detail=(
                "Median per-trade ROI. This checks whether the typical trade is "
                "profitable. 0% or lower gets zero score, "
                f"{settings.scoring_profitability_roi_full_score_at:.2%} reaches full score."
            ),
        ),
        reference_detail_item(
            key="notional_roi",
            label="Return on traded notional",
            value=profitability_roi(metrics),
            value_kind="percent",
            detail=(
                "Reference only. Net realized PnL divided by reconstructed entry "
                "notional. It ignores how much of its equity the wallet puts at risk, "
                "so it is not scored."
            ),
        ),
        reference_detail_item(
            key="net_pnl_reference",
            label="Net PnL",
            value=metrics.net_pnl_usd,
            value_kind="currency",
            detail=(
                "Reference only. Absolute dollar PnL is not scored. Includes realized "
                "partial closes from still-open trades."
            ),
        ),
    ]


def consistency_score_items(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> list[WalletScoreDetailItem]:
    distribution_ratio = profit_distribution_ratio(metrics)
    distribution_score = profit_distribution_consistency_score(
        distribution_ratio,
        settings=settings,
    )
    largest_win_score = largest_win_dependency_score(
        metrics.largest_win_profit_share,
        settings=settings,
    )
    trade_roi_stability_score = roi_stability_score(
        metrics.trade_roi_stddev,
        full_score_at_or_below=(
            settings.scoring_consistency_trade_roi_stddev_full_score_at_or_below
        ),
        zero_score_at_or_above=(
            settings.scoring_consistency_trade_roi_stddev_zero_score_at_or_above
        ),
    )
    downside_stability_score = roi_stability_score(
        metrics.downside_trade_roi_stddev,
        full_score_at_or_below=(
            settings.scoring_consistency_downside_stddev_full_score_at_or_below
        ),
        zero_score_at_or_above=(
            settings.scoring_consistency_downside_stddev_zero_score_at_or_above
        ),
    )
    active_day_score = active_day_regularity_score(metrics, settings=settings)
    max_gap_score = max_inactive_gap_score(metrics.max_inactive_gap_days, settings=settings)
    weight_sum = score_group_weight_sum(
        settings.scoring_consistency_weight_profit_distribution,
        settings.scoring_consistency_weight_largest_win_dependency,
        settings.scoring_consistency_weight_trade_roi_stability,
        settings.scoring_consistency_weight_downside_stability,
        settings.scoring_consistency_weight_active_day_regularity,
        settings.scoring_consistency_weight_max_inactive_gap,
    )
    return [
        detail_item(
            key="profit_distribution",
            label="Profit distribution",
            value=distribution_ratio,
            value_kind="percent",
            score=distribution_score,
            weight=score_group_weight(
                settings.scoring_consistency_weight_profit_distribution,
                weight_sum,
            ),
            detail=(
                "Effective winning trades divided by winning trades. "
                f"{settings.scoring_consistency_profit_distribution_full_score_ratio:.0%} "
                "reaches full score."
            ),
        ),
        detail_item(
            key="largest_win_dependency",
            label="Largest win dependency",
            value=metrics.largest_win_profit_share,
            value_kind="percent",
            score=largest_win_score,
            weight=score_group_weight(
                settings.scoring_consistency_weight_largest_win_dependency,
                weight_sum,
            ),
            detail="Largest winning trade as share of gross profit. Lower is better.",
        ),
        detail_item(
            key="trade_roi_stability",
            label="Trade ROI stability",
            value=metrics.trade_roi_stddev,
            value_kind="percent",
            score=trade_roi_stability_score,
            weight=score_group_weight(
                settings.scoring_consistency_weight_trade_roi_stability,
                weight_sum,
            ),
            detail="Population standard deviation of closed-trade ROI. Lower is better.",
        ),
        detail_item(
            key="downside_stability",
            label="Downside stability",
            value=metrics.downside_trade_roi_stddev,
            value_kind="percent",
            score=downside_stability_score,
            weight=score_group_weight(
                settings.scoring_consistency_weight_downside_stability,
                weight_sum,
            ),
            detail="Population standard deviation of losing closed-trade ROI. Lower is better.",
        ),
        detail_item(
            key="active_day_regularity",
            label="Active day regularity",
            value=active_day_ratio(metrics, settings=settings),
            value_kind="percent",
            score=active_day_score,
            weight=score_group_weight(
                settings.scoring_consistency_weight_active_day_regularity,
                weight_sum,
            ),
            detail=(
                "Closed-trade active days divided by scoring window. "
                f"{settings.scoring_consistency_active_day_full_score_ratio:.0%} "
                "reaches full score."
            ),
        ),
        detail_item(
            key="max_inactive_gap",
            label="Max inactive gap",
            value=(
                Decimal(metrics.max_inactive_gap_days)
                if metrics.max_inactive_gap_days is not None
                else None
            ),
            value_kind="days",
            score=max_gap_score,
            weight=score_group_weight(
                settings.scoring_consistency_weight_max_inactive_gap,
                weight_sum,
            ),
            detail=(
                "Largest gap between closed-trade active days. "
                f"{settings.scoring_consistency_max_inactive_gap_zero_score_days} "
                "days or more scores zero."
            ),
        ),
    ]


def risk_score_items(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> list[WalletScoreDetailItem]:
    closed_trade_count = metrics.profitable_trade_count + metrics.losing_trade_count
    loss_ratio = metrics.gross_loss_usd / max_decimal(metrics.gross_profit_usd, ONE)
    realized_drawdown = realized_drawdown_ratio(metrics)
    current_drawdown = metrics.current_drawdown_pct or ZERO
    current_drawdown_penalty = current_drawdown_risk_penalty(
        current_drawdown,
        settings=settings,
    )
    open_stress_penalty = min_decimal(
        (metrics.open_position_stress_pct or ZERO)
        * settings.scoring_open_position_stress_penalty_max,
        settings.scoring_open_position_stress_penalty_max,
    )
    live_penalty = max_decimal(current_drawdown_penalty, open_stress_penalty)
    forced_exit_penalty = forced_exit_severity_penalty(metrics, settings=settings)
    live_risk_cap = current_drawdown_score_cap(current_drawdown, settings=settings)
    losing_rate = (
        Decimal(metrics.losing_trade_count) / Decimal(closed_trade_count)
        if closed_trade_count > 0
        else ZERO
    )
    realized_drawdown_penalty = min_decimal(
        realized_drawdown * settings.scoring_risk_realized_drawdown_penalty_per_ratio,
        settings.scoring_risk_realized_drawdown_penalty_max,
    )
    drawdown_items = (
        [
            penalty_detail_item(
                key="equity_drawdown",
                label="Equity drawdown",
                value=metrics.equity_max_drawdown_pct,
                value_kind="percent",
                penalty=equity_drawdown_penalty(metrics.equity_max_drawdown_pct, settings=settings),
                detail=(
                    "Largest peak-to-trough fall of the wallet's 30 day equity curve, "
                    "including unrealized losses. Penalty starts at "
                    f"{settings.scoring_risk_equity_drawdown_penalty_start_ratio:.0%} and "
                    f"reaches {settings.scoring_risk_equity_drawdown_penalty_max} points at "
                    f"{settings.scoring_risk_equity_drawdown_full_penalty_ratio:.0%}."
                ),
            ),
            reference_detail_item(
                key="realized_drawdown",
                label="Realized drawdown",
                value=realized_drawdown,
                value_kind="percent",
                detail=(
                    "Reference only while equity history is available. Closed-trade "
                    "drawdown divided by gross profit."
                ),
            ),
        ]
        if metrics.equity_max_drawdown_pct is not None
        else [
            penalty_detail_item(
                key="realized_drawdown",
                label="Realized drawdown (fallback)",
                value=realized_drawdown,
                value_kind="percent",
                penalty=realized_drawdown_penalty,
                detail=(
                    "Used because equity history is unavailable. Closed-trade drawdown "
                    "divided by gross profit."
                ),
            )
        ]
    )
    return [
        penalty_detail_item(
            key="loss_ratio",
            label="Loss ratio",
            value=loss_ratio,
            value_kind="percent",
            penalty=min_decimal(
                loss_ratio * settings.scoring_risk_loss_ratio_penalty_per_ratio,
                settings.scoring_risk_loss_ratio_penalty_max,
            ),
            detail="Gross loss divided by gross profit.",
        ),
        *drawdown_items,
        penalty_detail_item(
            key="underwater_adds",
            label="Adds into losing positions",
            value=metrics.underwater_add_ratio,
            value_kind="percent",
            penalty=underwater_add_penalty(metrics.underwater_add_ratio, settings=settings),
            detail=(
                "Share of closed-trade entry notional added while the position was at "
                "a loss. Averaging down hides losses until the trade closes. Penalty "
                f"starts at {settings.scoring_risk_underwater_add_penalty_start_ratio:.0%} "
                f"and reaches {settings.scoring_risk_underwater_add_penalty_max} points at "
                f"{settings.scoring_risk_underwater_add_full_penalty_ratio:.0%}."
            ),
        ),
        reference_detail_item(
            key="current_drawdown_candidate",
            label="Current drawdown candidate",
            value=metrics.current_drawdown_pct,
            value_kind="percent",
            detail=(
                "Candidate live penalty before comparing with margin stress. "
                "Penalty starts at "
                f"{settings.scoring_current_drawdown_penalty_start_ratio} and "
                "reaches max at "
                f"{settings.scoring_current_drawdown_full_penalty_ratio}: "
                f"{score_value(current_drawdown_penalty)} points."
            ),
        ),
        reference_detail_item(
            key="open_position_stress_candidate",
            label="Open-position stress candidate",
            value=metrics.open_position_stress_pct,
            value_kind="percent",
            detail=(
                "Candidate live penalty before comparing with current drawdown: "
                f"{score_value(open_stress_penalty)} points."
            ),
        ),
        penalty_detail_item(
            key="live_risk_penalty",
            label="Live risk penalty",
            value=live_penalty,
            value_kind="penalty",
            penalty=live_penalty,
            detail=(
                "Actual live-state risk penalty, using the larger candidate so the "
                "same open risk is not double-counted."
            ),
        ),
        penalty_detail_item(
            key="forced_exit_severity",
            label="Forced exit severity",
            value=forced_exit_severity_ratio(metrics),
            value_kind="percent",
            penalty=forced_exit_penalty,
            detail=(
                "Liquidation-tagged close notional divided by reconstructed entry "
                "notional. This counts forced exits as risk even when the "
                "reconstructed trade finished profitable."
            ),
        ),
        reference_detail_item(
            key="live_risk_score_cap",
            label="Live risk score cap",
            value=live_risk_cap,
            value_kind="score",
            detail=(
                "Caps final score when current drawdown is above "
                f"{settings.scoring_current_drawdown_score_cap_start_ratio}. "
                "The cap reaches zero at "
                f"{settings.scoring_current_drawdown_score_cap_zero_ratio}."
            ),
        ),
        penalty_detail_item(
            key="losing_rate",
            label="Losing trade rate",
            value=losing_rate,
            value_kind="percent",
            penalty=losing_rate * settings.scoring_risk_losing_trade_rate_penalty_per_ratio,
            detail="Losing closed trades divided by all closed trades.",
        ),
    ]


def realized_drawdown_ratio(metrics: WalletScoreMetrics) -> Decimal:
    drawdown_base = max_decimal(metrics.gross_profit_usd, abs(metrics.net_pnl_usd), ONE)
    return metrics.max_drawdown_usd / drawdown_base


def equity_drawdown_penalty(drawdown_pct: Decimal | None, *, settings: Settings) -> Decimal:
    return ramp_penalty(
        drawdown_pct,
        start=settings.scoring_risk_equity_drawdown_penalty_start_ratio,
        full=settings.scoring_risk_equity_drawdown_full_penalty_ratio,
        maximum=settings.scoring_risk_equity_drawdown_penalty_max,
    )


def underwater_add_penalty(ratio: Decimal | None, *, settings: Settings) -> Decimal:
    return ramp_penalty(
        ratio,
        start=settings.scoring_risk_underwater_add_penalty_start_ratio,
        full=settings.scoring_risk_underwater_add_full_penalty_ratio,
        maximum=settings.scoring_risk_underwater_add_penalty_max,
    )


def ramp_penalty(
    value: Decimal | None,
    *,
    start: Decimal,
    full: Decimal,
    maximum: Decimal,
) -> Decimal:
    """Zero up to ``start``, linear to ``maximum`` at ``full``, flat above."""

    if value is None or value <= start:
        return ZERO
    if value >= full or full <= start:
        return maximum
    return (value - start) / (full - start) * maximum


def copyability_score_items(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> list[WalletScoreDetailItem]:
    copy_size = copy_size_metrics(metrics, settings=settings)
    min_order = settings.trading_copy_min_order_notional_usd
    ratio_score = score_value((copy_size.ratio or ZERO) * HUNDRED)
    median_score = copy_notional_score(
        copy_size.median_copy_notional_usd,
        full_multiple=settings.scoring_copyability_median_full_score_multiple,
        min_order_usd=min_order,
    )
    p25_score = copy_notional_score(
        copy_size.p25_copy_notional_usd,
        full_multiple=settings.scoring_copyability_p25_full_score_multiple,
        min_order_usd=min_order,
    )
    execution_score = execution_simplicity_score(
        metrics.average_fills_per_trade,
        settings=settings,
    )
    forced_exit_score = forced_exit_fill_ratio_score(metrics, settings=settings)
    weight_sum = score_group_weight_sum(
        settings.scoring_copyability_weight_copy_size_ratio,
        settings.scoring_copyability_weight_median_copy_notional,
        settings.scoring_copyability_weight_p25_copy_notional,
        settings.scoring_copyability_weight_execution_simplicity,
        settings.scoring_copyability_weight_forced_exit_fill_ratio,
    )
    allocation_text = (
        f"our {metrics.copy_allocation_usd:.2f} USD allocation"
        if metrics.copy_allocation_usd is not None
        else "our allocation"
    )
    ratio_detail = (
        f"Share of closed trades whose entry, scaled by {allocation_text} against the "
        f"wallet's equity, reaches the {min_order} USD minimum order. Below "
        f"{settings.scoring_copyability_small_copy_min_ratio:.0%} the final score is "
        "capped, because rounding small trades up to the minimum would overweight them."
        if metrics.copy_scale is not None
        else (
            "The wallet's equity is unknown, so its trades cannot be scaled to our "
            "copy size and this input scores zero."
        )
    )
    return [
        detail_item(
            key="copy_size_ratio",
            label="Trades copyable at our size",
            value=copy_size.ratio,
            value_kind="percent",
            score=ratio_score,
            weight=score_group_weight(
                settings.scoring_copyability_weight_copy_size_ratio,
                weight_sum,
            ),
            detail=ratio_detail,
        ),
        detail_item(
            key="median_copy_notional",
            label="Median copied trade size",
            value=copy_size.median_copy_notional_usd,
            value_kind="currency",
            score=median_score,
            weight=score_group_weight(
                settings.scoring_copyability_weight_median_copy_notional,
                weight_sum,
            ),
            detail=(
                "Median closed-trade entry at our copy scale. "
                f"{settings.scoring_copyability_median_full_score_multiple}x the minimum "
                "order reaches full score."
            ),
        ),
        detail_item(
            key="p25_copy_notional",
            label="P25 copied trade size",
            value=copy_size.p25_copy_notional_usd,
            value_kind="currency",
            score=p25_score,
            weight=score_group_weight(
                settings.scoring_copyability_weight_p25_copy_notional,
                weight_sum,
            ),
            detail=(
                "25th percentile closed-trade entry at our copy scale. "
                f"{settings.scoring_copyability_p25_full_score_multiple}x the minimum "
                "order reaches full score."
            ),
        ),
        detail_item(
            key="execution_simplicity",
            label="Execution simplicity",
            value=metrics.average_fills_per_trade,
            value_kind="number",
            score=execution_score,
            weight=score_group_weight(
                settings.scoring_copyability_weight_execution_simplicity,
                weight_sum,
            ),
            detail=("Average entry and close fills per closed trade. Lower is easier to follow."),
        ),
        detail_item(
            key="forced_exit_fill_ratio",
            label="Forced exit fill ratio",
            value=forced_exit_fill_ratio(metrics),
            value_kind="percent",
            score=forced_exit_score,
            weight=score_group_weight(
                settings.scoring_copyability_weight_forced_exit_fill_ratio,
                weight_sum,
            ),
            detail=(
                "Liquidation-tagged reconstructed close fills divided by all "
                "reconstructed close fills. "
                f"{settings.scoring_copyability_forced_exit_fill_ratio_zero_score_ratio:.0%} "
                "or more scores zero for this input."
            ),
        ),
        cap_detail_item(
            key="cost_coverage",
            label="Edge over copy cost",
            value=cost_coverage_ratio(metrics),
            value_kind="multiple",
            detail=cost_coverage_detail(metrics, settings=settings),
        ),
        reference_detail_item(
            key="median_trade_notional",
            label="Median trade notional",
            value=metrics.median_trade_notional_usd,
            value_kind="currency",
            detail="Reference only. The wallet's own median closed-trade entry notional.",
        ),
    ]


def cost_coverage_detail(metrics: WalletScoreMetrics, *, settings: Settings) -> str:
    coverage = cost_coverage_ratio(metrics)
    copy_cost_usd = metrics.copy_cost_usd
    traded_notional_usd = metrics.traded_notional_usd
    if coverage is None or copy_cost_usd is None or traded_notional_usd <= ZERO:
        return (
            "Gross realized PnL divided by the cost of copying the same trades. No copy "
            "cost could be modeled for this wallet, so this cap does not apply."
        )
    min_ratio = settings.scoring_copyability_cost_coverage_min_ratio
    measured = (
        "Gross realized PnL, before the wallet's own fees, is "
        f"{metrics.total_pnl_usd / traded_notional_usd:.3%} of every dollar entered "
        f"and closed. Copying the same trades costs {copy_cost_usd / traded_notional_usd:.3%} "
        "of it: each market's taker fee plus "
        f"{settings.scoring_copyability_cost_coverage_slippage_bps} bps slippage per fill. "
    )
    threshold = cost_coverage_threshold(copy_source=metrics.copy_source, settings=settings)
    cap = cost_coverage_score_cap(coverage, copy_source=metrics.copy_source, settings=settings)
    if cap is not None and threshold < min_ratio:
        return (
            f"{measured}That is below the {threshold}x a wallet that is already copied "
            f"has to hold, so the final score is capped at {cap}."
        )
    if cap is not None:
        return f"{measured}That is below {min_ratio}x, so the final score is capped at {cap}."
    if min_ratio <= ZERO:
        return f"{measured}The cap is turned off."
    if coverage < min_ratio:
        return (
            f"{measured}That is below {min_ratio}x, but the wallet is already copied and "
            f"keeps its score down to {threshold}x."
        )
    return (
        f"{measured}Below {min_ratio}x the final score is capped, from "
        f"{settings.scoring_copyability_cost_coverage_max_score} down to 0."
    )


def copy_size_metrics(metrics: WalletScoreMetrics, *, settings: Settings) -> CopySizeMetrics:
    if metrics.copy_scale is None or not metrics.trade_notional_values:
        return CopySizeMetrics(
            ratio=None, median_copy_notional_usd=None, p25_copy_notional_usd=None
        )
    copied = sorted(value * metrics.copy_scale for value in metrics.trade_notional_values)
    min_order = settings.trading_copy_min_order_notional_usd
    copyable = sum(1 for value in copied if value >= min_order)
    median = median_decimal(copied)
    p25 = percentile_decimal(copied, Decimal("0.25"))
    return CopySizeMetrics(
        ratio=(Decimal(copyable) / Decimal(len(copied))).quantize(RATIO_QUANT),
        median_copy_notional_usd=median.quantize(SCORE_QUANT) if median is not None else None,
        p25_copy_notional_usd=p25.quantize(SCORE_QUANT) if p25 is not None else None,
    )


def copy_notional_score(
    copy_notional_usd: Decimal | None,
    *,
    full_multiple: Decimal,
    min_order_usd: Decimal,
) -> Decimal:
    if copy_notional_usd is None or copy_notional_usd <= ZERO:
        return ZERO
    target = min_order_usd * full_multiple
    if target <= ZERO:
        return HUNDRED
    return score_value(min_decimal(copy_notional_usd / target, ONE) * HUNDRED)


def recency_score_items(
    metrics: WalletScoreMetrics,
    *,
    now: datetime,
    settings: Settings,
) -> list[WalletScoreDetailItem]:
    age_days: Decimal | None = None
    if metrics.last_trade_time_ms is not None:
        age_ms = max(0, timestamp_ms(now) - int(metrics.last_trade_time_ms))
        age_days = Decimal(age_ms) / Decimal(86_400_000)
    return [
        detail_item(
            key="latest_trade_age",
            label="Latest activity age",
            value=age_days,
            value_kind="days",
            score=calculate_recency_score(
                metrics.last_trade_time_ms,
                now=now,
                stale_days=settings.scoring_stale_days,
            ),
            weight=ONE,
            detail=(
                f"Decays to zero after {settings.scoring_stale_days} days without a "
                "non-liquidation trading fill."
            ),
        )
    ]


def score_component_detail(
    *,
    key: str,
    label: str,
    score: Decimal,
    weight: Decimal,
    weight_sum: Decimal,
    detail: str,
    items: list[WalletScoreDetailItem],
) -> WalletScoreComponentDetail:
    effective_weight = weight / weight_sum if weight_sum > ZERO else ZERO
    return WalletScoreComponentDetail(
        key=key,
        label=label,
        score=score_value(score),
        weight=effective_weight,
        weighted_score=score_value(score * effective_weight),
        detail=detail,
        items=items,
    )


def detail_item(
    *,
    key: str,
    label: str,
    value: Decimal | None,
    value_kind: str,
    score: Decimal,
    weight: Decimal,
    detail: str,
) -> WalletScoreDetailItem:
    return WalletScoreDetailItem(
        key=key,
        label=label,
        value=value,
        value_kind=value_kind,
        score=score_value(score),
        weight=weight,
        contribution=score_value(score * weight),
        effect="add",
        detail=detail,
    )


def penalty_detail_item(
    *,
    key: str,
    label: str,
    value: Decimal | None,
    value_kind: str,
    penalty: Decimal,
    detail: str,
) -> WalletScoreDetailItem:
    return WalletScoreDetailItem(
        key=key,
        label=label,
        value=value,
        value_kind=value_kind,
        score=None,
        weight=None,
        contribution=score_value(penalty),
        effect="subtract",
        detail=detail,
    )


def reference_detail_item(
    *,
    key: str,
    label: str,
    value: Decimal | None,
    value_kind: str,
    detail: str,
) -> WalletScoreDetailItem:
    return WalletScoreDetailItem(
        key=key,
        label=label,
        value=value,
        value_kind=value_kind,
        score=None,
        weight=None,
        contribution=None,
        effect="reference",
        detail=detail,
    )


def cap_detail_item(
    *,
    key: str,
    label: str,
    value: Decimal | None,
    value_kind: str,
    detail: str,
) -> WalletScoreDetailItem:
    """An input that caps the final score instead of adding to its component."""

    return WalletScoreDetailItem(
        key=key,
        label=label,
        value=value,
        value_kind=value_kind,
        score=None,
        weight=None,
        contribution=None,
        effect="cap",
        detail=detail,
    )


def score_weight_sum(settings: Settings) -> Decimal:
    weight_sum = (
        settings.scoring_weight_pnl
        + settings.scoring_weight_consistency
        + settings.scoring_weight_risk
        + settings.scoring_weight_copyability
        + settings.scoring_weight_recency
    )
    return weight_sum if weight_sum > ZERO else ONE


def score_group_weight_sum(*weights: Decimal) -> Decimal:
    weight_sum = sum(weights, ZERO)
    return weight_sum if weight_sum > ZERO else ONE


def score_group_weight(weight: Decimal, weight_sum: Decimal) -> Decimal:
    if weight_sum <= ZERO:
        return ZERO
    return weight / weight_sum


def weighted_score(items: tuple[tuple[Decimal, Decimal], ...]) -> Decimal:
    weight_sum = score_group_weight_sum(*(weight for _, weight in items))
    return score_value(sum((score * weight for score, weight in items), ZERO) / weight_sum)


def score_sample_cap(
    trade_count: int,
    min_trades: int,
    *,
    max_score: Decimal,
) -> Decimal | None:
    if trade_count >= min_trades:
        return None
    min_trade_count = max(min_trades, 1)
    return score_value(Decimal(trade_count) / Decimal(min_trade_count) * max_score)


def calculate_profitability_score(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> Decimal:
    return score_from_items(profitability_score_items(metrics, settings=settings))


def score_from_items(items: list[WalletScoreDetailItem]) -> Decimal:
    """Weighted score of the scored detail items, so scores match their explanation."""

    return weighted_score(
        tuple((item.score or ZERO, item.weight or ZERO) for item in items if item.effect == "add")
    )


def penalty_from_items(items: list[WalletScoreDetailItem]) -> Decimal:
    return sum(
        ((item.contribution or ZERO) for item in items if item.effect == "subtract"),
        ZERO,
    )


def calculate_pnl_score(
    net_pnl_usd: Decimal,
    notional_usd: Decimal,
    *,
    settings: Settings,
) -> Decimal:
    roi = net_pnl_usd / notional_usd if notional_usd > ZERO else ZERO
    return profitability_ratio_score(
        roi,
        full_gain=settings.scoring_profitability_roi_full_score_at,
    )


def profitability_roi(metrics: WalletScoreMetrics) -> Decimal:
    if metrics.total_notional_usd <= ZERO:
        return ZERO
    return metrics.net_pnl_usd / metrics.total_notional_usd


def source_trade_roi_values(trades: ReconstructedWalletTrades) -> list[Decimal]:
    return [
        item.net_pnl_usd / item.entry_notional_usd
        for item in trades.items
        if item.status == "closed" and item.entry_notional_usd > ZERO
    ]


def realized_source_trade_roi_values(trades: ReconstructedWalletTrades) -> list[Decimal]:
    values: list[Decimal] = []
    for item in trades.items:
        if item.status == "closed":
            if item.entry_notional_usd > ZERO:
                values.append(item.net_pnl_usd / item.entry_notional_usd)
            continue
        realized_entry_notional_usd = realized_entry_notional_for_trade(item)
        if item.close_fill_count > 0 and realized_entry_notional_usd > ZERO:
            values.append(item.net_pnl_usd / realized_entry_notional_usd)
    return values


def source_trade_notional_values(trades: ReconstructedWalletTrades) -> list[Decimal]:
    return [
        item.entry_notional_usd
        for item in trades.items
        if item.status == "closed" and item.entry_notional_usd > ZERO
    ]


def average_fills_per_trade(trades: ReconstructedWalletTrades) -> Decimal | None:
    closed_items = [item for item in trades.items if item.status == "closed"]
    if not closed_items:
        return None
    total_fills = sum(
        (item.entry_fill_count + item.close_fill_count for item in closed_items),
        0,
    )
    return Decimal(total_fills) / Decimal(len(closed_items))


def largest_win_profit_share(trades: ReconstructedWalletTrades) -> Decimal | None:
    if trades.gross_profit_usd <= ZERO or not trades.winning_trade_pnls:
        return None
    largest_win = max((value for value in trades.winning_trade_pnls if value > ZERO), default=ZERO)
    if largest_win <= ZERO:
        return None
    return min_decimal(largest_win / trades.gross_profit_usd, ONE)


def standard_deviation_decimal(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    if len(values) == 1:
        return ZERO
    mean = sum(values, ZERO) / Decimal(len(values))
    variance = sum(((value - mean) * (value - mean) for value in values), ZERO) / Decimal(
        len(values)
    )
    if variance <= ZERO:
        return ZERO
    return variance.sqrt()


def max_inactive_gap_days(active_days: set[date]) -> int | None:
    if len(active_days) < 2:
        return None
    ordered_days = sorted(active_days)
    gaps = [
        max(0, (current_day - previous_day).days - 1)
        for previous_day, current_day in zip(ordered_days, ordered_days[1:], strict=False)
    ]
    return max(gaps, default=0)


def capped_trade_roi_values(
    values: list[Decimal],
    *,
    settings: Settings,
) -> list[Decimal]:
    return [
        clamp_decimal(
            value,
            settings.scoring_profitability_average_trade_roi_cap_min,
            settings.scoring_profitability_average_trade_roi_cap_max,
        )
        for value in values
    ]


def average_decimal(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values, ZERO) / Decimal(len(values))


def median_decimal(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / Decimal("2")


def percentile_decimal(values: list[Decimal], percentile: Decimal) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    clamped_percentile = clamp_decimal(percentile, ZERO, ONE)
    position = Decimal(len(ordered) - 1) * clamped_percentile
    lower_index = int(position.to_integral_value(rounding=ROUND_FLOOR))
    upper_index = min(lower_index + 1, len(ordered) - 1)
    fraction = position - Decimal(lower_index)
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * fraction


def profitability_ratio_score(
    value: Decimal,
    *,
    full_gain: Decimal,
) -> Decimal:
    if value <= ZERO or full_gain <= ZERO:
        return ZERO
    return score_value(min_decimal(value / full_gain, ONE) * HUNDRED)


def calculate_consistency_score(
    *,
    metrics: WalletScoreMetrics,
    settings: Settings,
) -> Decimal:
    distribution_score = profit_distribution_consistency_score(
        profit_distribution_ratio(metrics),
        settings=settings,
    )
    largest_win_score = largest_win_dependency_score(
        metrics.largest_win_profit_share,
        settings=settings,
    )
    trade_roi_stability_score = roi_stability_score(
        metrics.trade_roi_stddev,
        full_score_at_or_below=(
            settings.scoring_consistency_trade_roi_stddev_full_score_at_or_below
        ),
        zero_score_at_or_above=(
            settings.scoring_consistency_trade_roi_stddev_zero_score_at_or_above
        ),
    )
    downside_stability_score = roi_stability_score(
        metrics.downside_trade_roi_stddev,
        full_score_at_or_below=(
            settings.scoring_consistency_downside_stddev_full_score_at_or_below
        ),
        zero_score_at_or_above=(
            settings.scoring_consistency_downside_stddev_zero_score_at_or_above
        ),
    )
    active_day_score = active_day_regularity_score(metrics, settings=settings)
    max_gap_score = max_inactive_gap_score(metrics.max_inactive_gap_days, settings=settings)
    return weighted_score(
        (
            (
                distribution_score,
                settings.scoring_consistency_weight_profit_distribution,
            ),
            (
                largest_win_score,
                settings.scoring_consistency_weight_largest_win_dependency,
            ),
            (
                trade_roi_stability_score,
                settings.scoring_consistency_weight_trade_roi_stability,
            ),
            (
                downside_stability_score,
                settings.scoring_consistency_weight_downside_stability,
            ),
            (
                active_day_score,
                settings.scoring_consistency_weight_active_day_regularity,
            ),
            (
                max_gap_score,
                settings.scoring_consistency_weight_max_inactive_gap,
            ),
        )
    )


def profit_distribution_ratio(metrics: WalletScoreMetrics) -> Decimal | None:
    if (
        metrics.effective_winning_trade_count is None
        or metrics.effective_winning_trade_count <= ZERO
        or metrics.profitable_trade_count <= 0
    ):
        return None
    return min_decimal(
        metrics.effective_winning_trade_count / Decimal(metrics.profitable_trade_count),
        ONE,
    )


def profit_distribution_consistency_score(
    distribution_ratio: Decimal | None,
    *,
    settings: Settings,
) -> Decimal:
    if distribution_ratio is None or distribution_ratio <= ZERO:
        return ZERO
    return score_value(
        min_decimal(
            distribution_ratio / settings.scoring_consistency_profit_distribution_full_score_ratio,
            ONE,
        )
        * HUNDRED
    )


def largest_win_dependency_score(
    largest_win_profit_share: Decimal | None,
    *,
    settings: Settings,
) -> Decimal:
    return inverse_range_score(
        largest_win_profit_share,
        settings.scoring_consistency_largest_win_full_score_at_or_below,
        settings.scoring_consistency_largest_win_zero_score_at_or_above,
    )


def roi_stability_score(
    roi_stddev: Decimal | None,
    *,
    full_score_at_or_below: Decimal,
    zero_score_at_or_above: Decimal,
) -> Decimal:
    return inverse_range_score(
        roi_stddev,
        full_score_at_or_below,
        zero_score_at_or_above,
    )


def active_day_ratio(metrics: WalletScoreMetrics, *, settings: Settings) -> Decimal:
    window_days = max(settings.scoring_window_days, 1)
    return min_decimal(Decimal(metrics.active_days) / Decimal(window_days), ONE)


def active_day_regularity_score(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> Decimal:
    return score_value(
        min_decimal(
            active_day_ratio(metrics, settings=settings)
            / settings.scoring_consistency_active_day_full_score_ratio,
            ONE,
        )
        * HUNDRED
    )


def max_inactive_gap_score(
    max_inactive_gap_days: int | None,
    *,
    settings: Settings,
) -> Decimal:
    if max_inactive_gap_days is None:
        return ZERO
    return inverse_range_score(
        Decimal(max_inactive_gap_days),
        Decimal(settings.scoring_consistency_max_inactive_gap_full_score_days),
        Decimal(settings.scoring_consistency_max_inactive_gap_zero_score_days),
    )


def inverse_range_score(
    value: Decimal | None,
    full_score_at_or_below: Decimal,
    zero_score_at_or_above: Decimal,
) -> Decimal:
    if value is None:
        return ZERO
    if value <= full_score_at_or_below:
        return HUNDRED
    if value >= zero_score_at_or_above:
        return ZERO
    span = zero_score_at_or_above - full_score_at_or_below
    if span <= ZERO:
        return ZERO
    return score_value((zero_score_at_or_above - value) / span * HUNDRED)


def calculate_open_position_stress_pct(
    *,
    current_drawdown_pct: Decimal | None,
    current_margin_usage_pct: Decimal | None,
    current_notional_exposure_pct: Decimal | None,
    notional_full_ratio: Decimal,
) -> Decimal:
    notional_stress = ZERO
    if notional_full_ratio > ZERO and current_notional_exposure_pct is not None:
        notional_stress = current_notional_exposure_pct / notional_full_ratio

    stress = max_decimal(
        current_drawdown_pct or ZERO,
        current_margin_usage_pct or ZERO,
        notional_stress,
    )
    return min_decimal(stress, ONE).quantize(RATIO_QUANT)


def calculate_risk_score(
    *,
    metrics: WalletScoreMetrics,
    settings: Settings,
) -> Decimal:
    return score_value(HUNDRED - penalty_from_items(risk_score_items(metrics, settings=settings)))


def current_drawdown_risk_penalty(
    current_drawdown_pct: Decimal | None,
    *,
    settings: Settings,
) -> Decimal:
    if current_drawdown_pct is None:
        return ZERO
    start_ratio = settings.scoring_current_drawdown_penalty_start_ratio
    full_ratio = settings.scoring_current_drawdown_full_penalty_ratio
    if current_drawdown_pct <= start_ratio:
        return ZERO
    if current_drawdown_pct >= full_ratio:
        return settings.scoring_current_drawdown_penalty_max
    span = full_ratio - start_ratio
    if span <= ZERO:
        return settings.scoring_current_drawdown_penalty_max
    return (
        (current_drawdown_pct - start_ratio) / span * settings.scoring_current_drawdown_penalty_max
    )


def current_drawdown_score_cap(
    current_drawdown_pct: Decimal | None,
    *,
    settings: Settings,
) -> Decimal | None:
    if current_drawdown_pct is None:
        return None
    if current_drawdown_pct <= settings.scoring_current_drawdown_score_cap_start_ratio:
        return None
    return inverse_range_score(
        current_drawdown_pct,
        settings.scoring_current_drawdown_score_cap_start_ratio,
        settings.scoring_current_drawdown_score_cap_zero_ratio,
    )


def calculate_copyability_score(
    *,
    metrics: WalletScoreMetrics,
    settings: Settings,
) -> Decimal:
    return score_from_items(copyability_score_items(metrics, settings=settings))


def execution_simplicity_score(
    average_fills_per_trade: Decimal | None,
    *,
    settings: Settings,
) -> Decimal:
    return inverse_range_score(
        average_fills_per_trade,
        settings.scoring_copyability_execution_full_score_fills_per_trade_at_or_below,
        settings.scoring_copyability_execution_zero_score_fills_per_trade_at_or_above,
    )


def forced_exit_fill_ratio(metrics: WalletScoreMetrics) -> Decimal | None:
    if metrics.close_fill_count <= 0:
        return None
    return Decimal(metrics.liquidation_close_fill_count) / Decimal(metrics.close_fill_count)


def forced_exit_fill_ratio_score(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> Decimal:
    return inverse_range_score(
        forced_exit_fill_ratio(metrics),
        ZERO,
        settings.scoring_copyability_forced_exit_fill_ratio_zero_score_ratio,
    )


def forced_exit_severity_ratio(metrics: WalletScoreMetrics) -> Decimal:
    if metrics.total_notional_usd <= ZERO:
        return ZERO
    return metrics.liquidation_notional_usd / metrics.total_notional_usd


def forced_exit_severity_penalty(
    metrics: WalletScoreMetrics,
    *,
    settings: Settings,
) -> Decimal:
    severity = forced_exit_severity_ratio(metrics)
    return min_decimal(
        severity
        / settings.scoring_forced_exit_notional_full_ratio
        * settings.scoring_forced_exit_penalty_max,
        settings.scoring_forced_exit_penalty_max,
    )


def calculate_recency_score(
    last_fill_time_ms: int | None,
    *,
    now: datetime,
    stale_days: int,
) -> Decimal:
    if last_fill_time_ms is None:
        return ZERO
    age_ms = max(0, timestamp_ms(now) - int(last_fill_time_ms))
    age_days = Decimal(age_ms) / Decimal(86_400_000)
    stale_day_count = max(stale_days, 1)
    return score_value(HUNDRED - (age_days / Decimal(stale_day_count) * HUNDRED))


def calculate_penalty_score(
    *,
    metrics: WalletScoreMetrics,
    min_trades: int,
    recency_score: Decimal,
    settings: Settings,
) -> Decimal:
    penalty = sum(
        (
            item.value
            for item in calculate_penalty_items(
                metrics=metrics,
                min_trades=min_trades,
                recency_score=recency_score,
                settings=settings,
            )
        ),
        ZERO,
    )
    return score_value(penalty)


def calculate_penalty_items(
    *,
    metrics: WalletScoreMetrics,
    min_trades: int,
    recency_score: Decimal,
    settings: Settings,
) -> list[WalletScorePenaltyItem]:
    if metrics.trade_count <= 0:
        return [
            penalty_item(
                key="no_closed_trades",
                label="No closed trades",
                value=settings.scoring_penalty_no_closed_trades,
                max_value=settings.scoring_penalty_no_closed_trades,
                detail=(
                    "No closed source trades were reconstructed in the scoring window. "
                    f"Observed fills: {metrics.fill_count}, open trades: "
                    f"{metrics.open_trade_count}."
                ),
            )
        ]

    sample_size_penalty = ZERO
    if metrics.trade_count < min_trades:
        sample_size_penalty = (
            Decimal(min_trades - metrics.trade_count) / Decimal(min_trades)
        ) * settings.scoring_penalty_low_sample_max

    negative_pnl_penalty = ZERO
    if metrics.net_pnl_usd < ZERO:
        loss_base = abs(metrics.net_pnl_usd) + metrics.gross_profit_usd + ONE
        negative_pnl_penalty = min_decimal(
            abs(metrics.net_pnl_usd) / loss_base * settings.scoring_penalty_negative_pnl_max,
            settings.scoring_penalty_negative_pnl_max,
        )

    stale_penalty = settings.scoring_penalty_stale_recency if recency_score <= ZERO else ZERO

    open_only_penalty = (
        settings.scoring_penalty_open_only
        if metrics.open_trade_count > 0 and metrics.trade_count == 0
        else ZERO
    )
    current_drawdown_penalty = (
        settings.scoring_current_drawdown_missing_penalty
        if metrics.current_drawdown_status in {"unavailable", "zero_equity"}
        else ZERO
    )

    return [
        penalty_item(
            key="sample_size",
            label="Low trade sample",
            value=sample_size_penalty,
            max_value=settings.scoring_penalty_low_sample_max,
            detail=(
                f"{metrics.trade_count} closed trades reconstructed; "
                f"target minimum is {min_trades}."
            ),
        ),
        penalty_item(
            key="current_drawdown_unavailable",
            label="Current drawdown unavailable",
            value=current_drawdown_penalty,
            max_value=settings.scoring_current_drawdown_missing_penalty,
            detail=("Live perp state was unavailable or had zero perp equity during scoring."),
        ),
        penalty_item(
            key="negative_pnl",
            label="Negative net PnL",
            value=negative_pnl_penalty,
            max_value=settings.scoring_penalty_negative_pnl_max,
            detail=(
                f"Net PnL is {metrics.net_pnl_usd}; gross profit is {metrics.gross_profit_usd}."
            ),
        ),
        penalty_item(
            key="stale_recency",
            label="Stale trading",
            value=stale_penalty,
            max_value=settings.scoring_penalty_stale_recency,
            detail=f"Recency score is {recency_score}.",
        ),
        penalty_item(
            key="open_only",
            label="Open-only activity",
            value=open_only_penalty,
            max_value=settings.scoring_penalty_open_only,
            detail=(
                f"{metrics.open_trade_count} open trades and {metrics.trade_count} closed trades."
            ),
        ),
    ]


def penalty_item(
    *,
    key: str,
    label: str,
    value: Decimal,
    max_value: Decimal,
    detail: str,
) -> WalletScorePenaltyItem:
    return WalletScorePenaltyItem(
        key=key,
        label=label,
        value=score_value(value),
        max_value=max_value,
        active=value > ZERO,
        detail=detail,
    )


def calculate_window_score(
    *,
    trades: int,
    net_pnl_usd: Decimal,
    notional_usd: Decimal,
    settings: Settings,
) -> Decimal:
    if trades <= 0:
        return ZERO
    activity_cap = max(settings.scoring_window_score_activity_trade_cap, 1)
    activity_score = score_value(
        Decimal(min(trades, activity_cap)) / Decimal(activity_cap) * HUNDRED
    )
    return weighted_score(
        (
            (
                calculate_pnl_score(net_pnl_usd, notional_usd, settings=settings),
                settings.scoring_window_score_weight_profitability,
            ),
            (activity_score, settings.scoring_window_score_weight_activity),
        )
    )


def calculate_profit_factor(gross_profit_usd: Decimal, gross_loss_usd: Decimal) -> Decimal | None:
    if gross_profit_usd <= ZERO and gross_loss_usd <= ZERO:
        return None
    if gross_loss_usd <= ZERO:
        return Decimal("999") if gross_profit_usd > ZERO else None
    return gross_profit_usd / gross_loss_usd


def base_metrics_from_row(row: Any) -> WalletScoreMetrics:
    return WalletScoreMetrics(
        wallet_address=str(row["wallet_address"]),
        fill_count=int(row["fill_count"] or 0),
        trade_count=0,
        ignored_fill_count=0,
        open_trade_count=0,
        close_fill_count=0,
        unique_coin_count=0,
        active_days=0,
        total_notional_usd=ZERO,
        average_trade_notional_usd=ZERO,
        median_trade_notional_usd=None,
        p25_trade_notional_usd=None,
        average_fills_per_trade=None,
        average_trade_roi=None,
        median_trade_roi=None,
        total_pnl_usd=ZERO,
        total_fee_usd=ZERO,
        net_pnl_usd=ZERO,
        gross_profit_usd=ZERO,
        gross_loss_usd=ZERO,
        profitable_trade_count=0,
        losing_trade_count=0,
        effective_winning_trade_count=None,
        largest_win_profit_share=None,
        trade_roi_stddev=None,
        downside_trade_roi_stddev=None,
        max_inactive_gap_days=None,
        liquidation_fill_count=int(row["liquidation_fill_count"] or 0),
        liquidation_event_count=int(row["liquidation_event_count"] or 0),
        liquidation_trade_count=0,
        liquidation_close_fill_count=0,
        liquidation_notional_usd=decimal_value(row["liquidation_notional_usd"]),
        max_coin_notional_usd=ZERO,
        max_drawdown_usd=ZERO,
        current_perp_equity_usd=None,
        current_account_value_usd=None,
        current_unrealized_pnl_usd=None,
        current_drawdown_pct=None,
        current_margin_usage_pct=None,
        current_notional_exposure_pct=None,
        open_position_stress_pct=None,
        current_drawdown_status="disabled",
        first_trade_time_ms=(
            int(row["first_fill_time_ms"]) if row["first_fill_time_ms"] is not None else None
        ),
        last_trade_time_ms=(
            int(row["last_activity_time_ms"]) if row["last_activity_time_ms"] is not None else None
        ),
        trades_24h=0,
        notional_24h=ZERO,
        net_pnl_24h=ZERO,
        trades_7d=0,
        notional_7d=ZERO,
        net_pnl_7d=ZERO,
    )


def metrics_with_reconstructed_trades(
    base_metrics: WalletScoreMetrics,
    trades: ReconstructedWalletTrades | None,
    *,
    settings: Settings,
    as_of_ms: int | None = None,
) -> WalletScoreMetrics:
    if trades is None:
        return WalletScoreMetrics(
            wallet_address=base_metrics.wallet_address,
            fill_count=base_metrics.fill_count,
            trade_count=0,
            ignored_fill_count=base_metrics.fill_count,
            open_trade_count=0,
            close_fill_count=0,
            unique_coin_count=0,
            active_days=0,
            total_notional_usd=ZERO,
            average_trade_notional_usd=ZERO,
            median_trade_notional_usd=None,
            p25_trade_notional_usd=None,
            average_fills_per_trade=None,
            average_trade_roi=None,
            median_trade_roi=None,
            total_pnl_usd=ZERO,
            total_fee_usd=ZERO,
            net_pnl_usd=ZERO,
            gross_profit_usd=ZERO,
            gross_loss_usd=ZERO,
            profitable_trade_count=0,
            losing_trade_count=0,
            effective_winning_trade_count=None,
            largest_win_profit_share=None,
            trade_roi_stddev=None,
            downside_trade_roi_stddev=None,
            max_inactive_gap_days=None,
            liquidation_fill_count=base_metrics.liquidation_fill_count,
            liquidation_event_count=base_metrics.liquidation_event_count,
            liquidation_trade_count=0,
            liquidation_close_fill_count=0,
            liquidation_notional_usd=ZERO,
            max_coin_notional_usd=ZERO,
            max_drawdown_usd=ZERO,
            current_perp_equity_usd=base_metrics.current_perp_equity_usd,
            current_account_value_usd=base_metrics.current_account_value_usd,
            current_unrealized_pnl_usd=base_metrics.current_unrealized_pnl_usd,
            current_drawdown_pct=base_metrics.current_drawdown_pct,
            current_margin_usage_pct=base_metrics.current_margin_usage_pct,
            current_notional_exposure_pct=base_metrics.current_notional_exposure_pct,
            open_position_stress_pct=base_metrics.open_position_stress_pct,
            current_drawdown_status=base_metrics.current_drawdown_status,
            first_trade_time_ms=base_metrics.first_trade_time_ms,
            last_trade_time_ms=base_metrics.last_trade_time_ms,
            trades_24h=0,
            notional_24h=ZERO,
            net_pnl_24h=ZERO,
            trades_7d=0,
            notional_7d=ZERO,
            net_pnl_7d=ZERO,
        )

    ignored_fill_count = trades.unmatched_close_fill_count + trades.preexisting_open_fill_count
    trade_roi_values = source_trade_roi_values(trades)
    profitability_trade_roi_values = realized_source_trade_roi_values(trades)
    trade_notional_values = source_trade_notional_values(trades)
    downside_trade_roi_values = [value for value in trade_roi_values if value < ZERO]
    return WalletScoreMetrics(
        wallet_address=base_metrics.wallet_address,
        fill_count=base_metrics.fill_count,
        trade_count=trades.closed_trade_count,
        ignored_fill_count=ignored_fill_count,
        open_trade_count=trades.open_trade_count,
        close_fill_count=trades.close_fill_count,
        unique_coin_count=trades.unique_coin_count,
        active_days=trades.active_day_count,
        total_notional_usd=trades.realized_entry_notional_usd,
        average_trade_notional_usd=trades.average_trade_notional_usd,
        median_trade_notional_usd=median_decimal(trade_notional_values),
        p25_trade_notional_usd=percentile_decimal(trade_notional_values, Decimal("0.25")),
        average_fills_per_trade=average_fills_per_trade(trades),
        average_trade_roi=average_decimal(
            capped_trade_roi_values(profitability_trade_roi_values, settings=settings)
        ),
        median_trade_roi=median_decimal(profitability_trade_roi_values),
        total_pnl_usd=trades.realized_pnl_usd,
        total_fee_usd=trades.fee_usd,
        net_pnl_usd=trades.net_pnl_usd,
        gross_profit_usd=trades.gross_profit_usd,
        gross_loss_usd=trades.gross_loss_usd,
        profitable_trade_count=trades.winning_trade_count,
        losing_trade_count=trades.losing_trade_count,
        effective_winning_trade_count=trades.effective_winning_trade_count,
        largest_win_profit_share=largest_win_profit_share(trades),
        trade_roi_stddev=standard_deviation_decimal(trade_roi_values),
        downside_trade_roi_stddev=(
            standard_deviation_decimal(downside_trade_roi_values)
            if downside_trade_roi_values
            else ZERO
        ),
        max_inactive_gap_days=max_inactive_gap_days(trades.active_days),
        liquidation_fill_count=base_metrics.liquidation_fill_count,
        liquidation_event_count=base_metrics.liquidation_event_count,
        liquidation_trade_count=trades.liquidation_trade_count,
        liquidation_close_fill_count=trades.liquidation_close_fill_count,
        liquidation_notional_usd=trades.liquidation_notional_usd,
        max_coin_notional_usd=trades.max_coin_notional_usd,
        max_drawdown_usd=trades.max_drawdown_usd,
        current_perp_equity_usd=base_metrics.current_perp_equity_usd,
        current_account_value_usd=base_metrics.current_account_value_usd,
        current_unrealized_pnl_usd=base_metrics.current_unrealized_pnl_usd,
        current_drawdown_pct=base_metrics.current_drawdown_pct,
        current_margin_usage_pct=base_metrics.current_margin_usage_pct,
        current_notional_exposure_pct=base_metrics.current_notional_exposure_pct,
        open_position_stress_pct=base_metrics.open_position_stress_pct,
        current_drawdown_status=base_metrics.current_drawdown_status,
        first_trade_time_ms=trades.first_trade_time_ms,
        last_trade_time_ms=base_metrics.last_trade_time_ms,
        trades_24h=trades.trades_24h,
        notional_24h=trades.notional_24h,
        net_pnl_24h=trades.net_pnl_24h,
        trades_7d=trades.trades_7d,
        notional_7d=trades.notional_7d,
        net_pnl_7d=trades.net_pnl_7d,
        trade_notional_values=tuple(trade_notional_values),
        underwater_add_ratio=(
            (trades.closed_underwater_add_notional_usd / trades.closed_entry_notional_usd).quantize(
                RATIO_QUANT
            )
            if trades.closed_entry_notional_usd > ZERO
            else None
        ),
        typical_hold_hours=(
            source_typical_hold_hours(trades, as_of_ms=as_of_ms) if as_of_ms is not None else None
        ),
        traded_notional_by_coin=traded_notional_by_coin(trades),
    )


def traded_notional_by_coin(trades: ReconstructedWalletTrades) -> tuple[tuple[str, Decimal], ...]:
    """Realized entry plus close notional per coin, the trading behind realized PnL.

    It holds the same trades as ``realized_pnl_usd``: closed trades and the closed
    part of open ones.
    """

    totals: dict[str, Decimal] = {}
    for item in trades.items:
        notional = realized_entry_notional_for_trade(item) + item.close_notional_usd
        if notional > ZERO:
            totals[item.coin] = totals.get(item.coin, ZERO) + notional
    return tuple(sorted(totals.items()))


def score_value(value: Decimal) -> Decimal:
    return clamp_decimal(value, ZERO, HUNDRED).quantize(SCORE_QUANT)


def clamp_decimal(value: Decimal, low: Decimal, high: Decimal) -> Decimal:
    return max_decimal(low, min_decimal(value, high))


def min_decimal(left: Decimal, right: Decimal) -> Decimal:
    return left if left <= right else right


def max_decimal(*values: Decimal) -> Decimal:
    return max(values)


def decimal_value(value: Any) -> Decimal:
    if value is None:
        return ZERO
    try:
        return Decimal(str(value))
    except InvalidOperation, ValueError:
        return ZERO


def timestamp_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)
