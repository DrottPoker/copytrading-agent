from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.schemas.base import CamelModel


class PaperExperimentRulesRead(CamelModel):
    """The copy rules a paper experiment account changes; see app.services.paper_experiments."""

    # An add to a position the source held before it was copied opens a copy
    # sized by the add alone, and that copy's adds copy their own size only.
    join_preexisting_on_add: bool = False
    wait_for_minimum: bool = False
    share_cross_market: bool = False
    # Copies of a source that stayed reduce only this long close at market.
    retained_source_max_hold_hours: Decimal | None = None
    # Copies open and grow only for sources that typically hold at least this long.
    min_source_hold_hours: Decimal | None = None


class PaperExperimentRulesRequest(PaperExperimentRulesRead):
    retained_source_max_hold_hours: Decimal | None = Field(
        default=None,
        ge=Decimal("0.25"),
        le=Decimal("720"),
    )
    min_source_hold_hours: Decimal | None = Field(
        default=None,
        ge=Decimal("0.1"),
        le=Decimal("168"),
    )

    @model_validator(mode="after")
    def changes_a_rule(self) -> Self:
        if self.wait_for_minimum and self.join_preexisting_on_add:
            raise ValueError("Waiting for the minimum requires a new source position.")
        if (
            not self.share_cross_market
            and not self.wait_for_minimum
            and not self.join_preexisting_on_add
            and self.retained_source_max_hold_hours is None
            and self.min_source_hold_hours is None
        ):
            raise ValueError("An experiment account must change at least one rule.")
        return self


class PaperTradingAccountCreateRequest(CamelModel):
    account_type: Literal["paper", "live"] = "paper"
    starting_balance_usd: Decimal = Field(gt=0, le=Decimal("1000000000"))
    # Null creates an account on the live rules.
    experiment: PaperExperimentRulesRequest | None = None


class PaperTradingAccountRead(CamelModel):
    balance_epoch: int = 1
    ledger_cash_usd: Decimal | None = None
    ledger_equity_usd: Decimal | None = None
    ledger_blocked_at: datetime | None = None
    valuation_issue: str | None = None
    valuation_issue_since: datetime | None = None
    last_marked_at: datetime | None = None
    key: str
    label: str
    starting_balance_usd: Decimal
    cash_balance_usd: Decimal
    equity_usd: Decimal | None
    valuation_basis: str = "marked"
    margin_usage_pct: Decimal | None = None
    notional_headroom_usd: Decimal | None = None
    pending_close_count: int = 0
    realized_pnl_usd: Decimal
    unrealized_pnl_usd: Decimal | None = None
    total_pnl_usd: Decimal | None = None
    total_pnl_pct: Decimal | None = None
    open_position_count: int = 0
    open_notional_usd: Decimal = Decimal("0")
    open_margin_usd: Decimal = Decimal("0")
    fee_usd: Decimal
    funding_usd: Decimal = Decimal("0")
    enabled: bool
    exit_only_at: datetime | None = None
    exit_only_reason: str | None = None
    # The app version and copy policy the trading worker decides with.
    app_version: str | None = None
    policy_fingerprint: str | None = None
    policy_started_at: datetime | None = None
    # Set on an experiment account, whose results never predict live results.
    experiment: PaperExperimentRulesRead | None = None
    created_at: datetime
    updated_at: datetime


class PaperCopyAllocationRead(CamelModel):
    id: UUID
    account_key: str
    source_wallet: str
    source_label: str | None = None
    rank: int
    pool_rank: int | None = None
    score: Decimal | None
    allocation_pct: Decimal
    allocation_usd: Decimal | None
    open_margin_usd: Decimal = Decimal("0")
    remaining_allocation_usd: Decimal | None = Decimal("0")
    pocket_used_pct: Decimal | None = None
    max_total_allocation_pct: Decimal
    active: bool
    has_realtime_slot: bool = False
    is_realtime_monitored: bool = False
    can_open_new_positions: bool = False
    monitor_status: str = "waiting"
    source_status: str = "waiting_for_slot"
    source_status_reason: str = "unknown"
    updated_at: datetime


class PaperPositionRead(CamelModel):
    manual_close_requested_at: datetime | None = None
    id: UUID
    account_key: str
    source_wallet: str
    source_label: str | None = None
    coin: str
    side: str
    size: Decimal
    entry_price: Decimal
    notional_usd: Decimal
    leverage: Decimal
    margin_usd: Decimal
    margin_mode: str = "cross"
    funding_usd: Decimal = Decimal("0")
    realized_pnl_usd: Decimal
    mark_price: Decimal | None = None
    current_notional_usd: Decimal | None = None
    unrealized_pnl_usd: Decimal | None = None
    unrealized_pnl_pct: Decimal | None = None
    price_updated_at: datetime | None = None
    fee_usd: Decimal
    add_fill_count: int = 0
    close_fill_count: int = 0
    # Experiment state: a copy that joined its source late, and when its source
    # was first seen reduce only by the experiment time limit.
    joined_preexisting: bool = False
    source_retained_at: datetime | None = None
    opened_at: datetime
    entry_execution_delay_ms: int | None
    created_at: datetime
    updated_at: datetime


class PaperCopyFillRead(CamelModel):
    id: UUID
    account_key: str
    source_wallet: str
    source_label: str | None = None
    source_fill_id: str
    sequence_index: int
    coin: str
    action: str
    side: str | None
    price: Decimal | None
    size: Decimal | None
    notional_usd: Decimal | None
    leverage: Decimal | None
    margin_usd: Decimal | None
    fee_usd: Decimal
    realized_pnl_usd: Decimal
    source_price: Decimal | None
    observed_price: Decimal | None
    execution_price: Decimal | None
    price_drift_bps: Decimal | None
    price_source: str | None
    max_price_drift_bps: Decimal | None
    source_size: Decimal | None
    source_notional_usd: Decimal | None
    source_perp_equity_usd: Decimal | None
    source_account_value_usd: Decimal | None
    source_exposure_pct: Decimal | None
    allocation_pct: Decimal | None
    allocation_usd: Decimal | None
    skipped_reason: str | None
    min_order_adjusted: bool = False
    original_notional_usd: Decimal | None = None
    adjusted_notional_usd: Decimal | None = None
    min_order_notional_usd: Decimal | None = None
    # The experiment rule that made this fill differ from the live rules.
    experiment_rule: str | None = None
    filled_at: datetime
    created_at: datetime


class PaperTradingPolicyRead(CamelModel):
    enabled: bool
    # The copy engine version and the fingerprint of the copy policy these
    # settings make; paper fills record the fingerprint they were decided under.
    engine_version: str
    fingerprint: str
    top_wallet_count: int
    source_allocation_pct: Decimal
    max_total_allocation_pct: Decimal
    max_source_exposure_multiple: Decimal
    max_total_exposure_multiple: Decimal
    max_net_exposure_multiple: Decimal
    max_coin_exposure_multiple: Decimal
    min_order_notional_usd: Decimal
    min_order_round_up_ratio: Decimal
    # Base taker rate; a HIP-3 market scales it by its deployer fee scale and growth mode.
    fee_rate: Decimal
    slippage_bps: Decimal
    order_book_limit_bps: Decimal | None = None
    latency_ms: int
    max_price_drift_bps: Decimal
    use_live_mid_price: bool
    market_price_cache_enabled: bool
    market_price_cache_stale_seconds: float


class RealtimeMonitoringRead(CamelModel):
    status: str = "disconnected"
    desired_wallets: list[str] = Field(default_factory=list)
    monitored_wallets: list[str] = Field(default_factory=list)
    # Sources with copies but no realtime slot whose exits are followed by polling.
    exit_watched_wallets: list[str] = Field(default_factory=list)
    worker_role: str | None = None
    worker_instance_id: str | None = None
    updated_at: datetime | None = None


class PaperWalletPerformanceRead(CamelModel):
    """Copy results of one source in one paper account since the account's last reset."""

    account_key: str
    source_wallet: str
    source_label: str | None = None
    rank: int | None = None
    pool_rank: int | None = None
    score: Decimal | None = None
    allocation_pct: Decimal | None = None
    active: bool
    monitor_status: str = "history"
    open_position_count: int
    copied_fill_count: int
    skipped_fill_count: int
    closed_trade_count: int = 0
    realized_pnl_usd: Decimal
    fee_usd: Decimal
    funding_usd: Decimal = Decimal("0")
    net_realized_pnl_usd: Decimal
    unrealized_pnl_usd: Decimal
    total_pnl_usd: Decimal
    monitored_seconds: int = 0
    monitored_hours: Decimal = Decimal("0")
    net_realized_pnl_per_monitored_hour_usd: Decimal | None = None
    total_pnl_per_monitored_hour_usd: Decimal | None = None
    first_monitored_at: datetime | None = None
    current_monitoring_started_at: datetime | None = None
    last_monitored_at: datetime | None = None
    open_notional_usd: Decimal
    open_margin_usd: Decimal
    last_fill_at: datetime | None = None


class PaperClosedTradeRead(CamelModel):
    """One round trip: from the opening fill to the fill that left the position flat."""

    id: UUID
    account_key: str
    source_wallet: str
    source_label: str | None = None
    source_fill_id: str
    coin: str
    close_type: str
    side: str | None
    entry_price: Decimal | None = None
    exit_price: Decimal | None
    size: Decimal | None
    entry_notional_usd: Decimal | None = None
    notional_usd: Decimal | None
    leverage: Decimal | None
    margin_usd: Decimal | None
    fee_usd: Decimal
    funding_usd: Decimal = Decimal("0")
    realized_pnl_usd: Decimal
    net_pnl_usd: Decimal
    open_fill_count: int = 0
    close_fill_count: int = 0
    is_source_liquidation: bool = False
    is_paper_liquidation: bool = False
    is_time_limit_close: bool = False
    opened_at: datetime | None = None
    closed_at: datetime
    duration_ms: int | None = None
    created_at: datetime


class PaperRecoveryHealth(CamelModel):
    depleted_orders: int = 0
    pending_funding: int = 0
    missing_oracles: int = 0
    missing_rates: int = 0
    pending_funding_hours: int = 0
    oldest_funding_at: datetime | None = None
    unpriced_books: int = 0
    unpriced_ms: int = 0
    pending_exits: int
    oldest_exit_at: datetime | None
    oldest_pending_at: datetime | None
    replay_age_seconds: int | None
    duplicate_rate: Decimal
    stalled_passes: int


PaperSummaryView = Literal["full", "overview", "research"]


class PaperTradingSummaryResponse(CamelModel):
    # Research loads executions and source performance for this account only.
    detail_account_key: str | None = None
    recovery: PaperRecoveryHealth | None = None
    policy: PaperTradingPolicyRead
    accounts: list[PaperTradingAccountRead]
    allocations: list[PaperCopyAllocationRead]
    positions: list[PaperPositionRead]
    wallet_performance: list[PaperWalletPerformanceRead]
    recent_fills: list[PaperCopyFillRead]
    realtime_monitoring: RealtimeMonitoringRead
    updated_at: datetime
    market_data_status: str


class PaperEquityPointRead(CamelModel):
    recorded_at: datetime
    equity_usd: Decimal
    # Exposure at mark and the BTC price when the snapshot was taken; None on
    # snapshots from before they were recorded.
    long_notional_usd: Decimal | None = None
    short_notional_usd: Decimal | None = None
    btc_price: Decimal | None = None


class PaperTradeStatsRead(CamelModel):
    trade_count: int
    win_count: int
    loss_count: int
    gross_profit_usd: Decimal
    gross_loss_usd: Decimal
    net_pnl_usd: Decimal
    best_trade_usd: Decimal
    worst_trade_usd: Decimal
    longest_win_streak: int
    longest_loss_streak: int
    current_streak_count: int
    current_streak_kind: Literal["win", "loss"] | None = None


class PaperPolicySegmentRead(CamelModel):
    """The fills of one copy policy since the account's last reset.

    PnL and fees are those of the fills decided under the policy: a position
    opened under one policy and closed under the next counts for the next.
    """

    policy_fingerprint: str | None = None
    engine_version: str | None = None
    app_versions: list[str] = Field(default_factory=list)
    fill_count: int
    copied_fill_count: int
    realized_pnl_usd: Decimal
    fee_usd: Decimal
    first_filled_at: datetime
    last_filled_at: datetime
    is_current: bool
    # Settings that differ from the current policy, "engine_version" when the
    # code differs, and "new_settings" for settings this policy did not record
    # yet; None when the policy was not recorded.
    changed_settings: list[str] | None = None


class PaperAccountPerformanceResponse(CamelModel):
    attribution: dict[str, Any] | None = None
    """Equity history and round trip statistics of one paper account since its last reset."""

    account_key: str
    starting_balance_usd: Decimal
    stats_started_at: datetime
    snapshot_interval_seconds: int
    equity_points: list[PaperEquityPointRead]
    equity_snapshot_count: int
    peak_equity_usd: Decimal | None = None
    max_drawdown_usd: Decimal
    max_drawdown_pct: Decimal | None = None
    max_drawdown_peak_at: datetime | None = None
    max_drawdown_trough_at: datetime | None = None
    trade_stats: PaperTradeStatsRead
    closed_trades: list[PaperClosedTradeRead]
    policy_fingerprint: str
    policy_started_at: datetime | None = None
    # Oldest first; more than one, or one that is not current, means the
    # statistics mix results of different copy policies.
    policy_segments: list[PaperPolicySegmentRead] = Field(default_factory=list)
    policy_mixed: bool = False
    updated_at: datetime
