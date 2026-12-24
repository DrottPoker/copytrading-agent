from datetime import datetime
from decimal import Decimal
from typing import Literal

from app.schemas.base import CamelModel
from app.schemas.paper_trading import PaperExperimentRulesRead

# Paper analytics periods: since the account's last reset, since it moved onto
# its current copy policy, the last 7 or 30 days of the reset, or all history.
AnalyticsPeriod = Literal["reset", "policy", "7d", "30d", "all"]
# How deep a wallet's current drawdown is by the scoring thresholds, or why it is unknown.
DrawdownLevel = Literal["low", "penalized", "capped", "unavailable", "zero_equity", "disabled"]


class AnalyticsOverview(CamelModel):
    pool_wallet_count: int
    enabled_wallet_count: int
    scored_wallet_count: int
    scoring_coverage_pct: Decimal | None
    average_score: Decimal | None


class AnalyticsScoreAverages(CamelModel):
    score: Decimal | None
    profitability_score: Decimal | None
    consistency_score: Decimal | None
    risk_score: Decimal | None
    copyability_score: Decimal | None
    recency_score: Decimal | None
    penalty_score: Decimal | None


class AnalyticsBucket(CamelModel):
    label: str
    count: int
    pct: Decimal | None


class AnalyticsWalletRow(CamelModel):
    wallet_address: str
    label: str | None = None
    pool_rank: int | None = None
    score: Decimal | None = None
    trade_count: int
    copyable_pnl_usd: Decimal
    win_rate: Decimal | None = None
    profit_factor: Decimal | None = None
    max_drawdown_pct: Decimal | None = None
    current_drawdown_pct: Decimal | None = None
    margin_stress_pct: Decimal | None = None
    current_drawdown_status: str
    current_drawdown_level: DrawdownLevel
    last_seen_fill_at: datetime | None = None


class AnalyticsSourcePerformanceRow(CamelModel):
    source_wallet: str
    source_label: str | None = None
    pool_rank: int | None = None
    score: Decimal | None = None
    closed_trade_count: int
    win_rate: Decimal | None = None
    net_pnl_usd: Decimal
    fee_usd: Decimal
    entry_notional_usd: Decimal
    roi_pct: Decimal | None = None
    average_duration_hours: Decimal | None = None
    last_closed_at: datetime | None = None


class AnalyticsCoinPerformanceRow(CamelModel):
    coin: str
    closed_trade_count: int
    win_rate: Decimal | None = None
    net_pnl_usd: Decimal
    fee_usd: Decimal
    entry_notional_usd: Decimal
    roi_pct: Decimal | None = None
    average_duration_hours: Decimal | None = None


class AnalyticsScopeAccount(CamelModel):
    key: str
    label: str
    balance_reset_at: datetime | None = None
    policy_started_at: datetime | None = None
    # Set on an experiment account, whose results never predict live results.
    experiment: PaperExperimentRulesRead | None = None


class AnalyticsScope(CamelModel):
    """The paper account and period the paper sections describe."""

    account_key: str | None = None
    period: AnalyticsPeriod
    since: datetime | None = None
    accounts: list[AnalyticsScopeAccount]


class AnalyticsCopyOutcomeCounts(CamelModel):
    copied: int
    missed: int
    blocked: int
    nothing_to_copy: int


class AnalyticsCopying(CamelModel):
    """What became of the source fills the account saw in the period."""

    entries: AnalyticsCopyOutcomeCounts
    exits: AnalyticsCopyOutcomeCounts
    # Closes recovery made after a source was seen flat: source exits not copied in time.
    recovery_close_count: int
    manual_close_count: int
    # Closes an experiment's time limit made for sources that turned reduce only.
    time_limit_close_count: int = 0
    # Skips without an entry or exit plan, such as an unsupported source fill.
    unknown_skip_count: int
    # Skips with a reason this version does not know; they count as missed.
    unclassified_skip_count: int
    # Missed entries out of the entries the rules let through.
    missed_entry_rate_pct: Decimal | None = None
    followed_trade_count: int
    captured_trade_count: int
    capture_rate_pct: Decimal | None = None


class AnalyticsPaperResults(CamelModel):
    """Closed trade results in the period and how much they lean on single sources.

    Open positions count at their current mark, whatever the period.
    """

    closed_trade_count: int
    closed_net_pnl_usd: Decimal
    gross_profit_usd: Decimal
    gross_loss_usd: Decimal
    worst_trade_usd: Decimal | None = None
    long_trade_count: int
    long_net_pnl_usd: Decimal
    short_trade_count: int
    short_net_pnl_usd: Decimal
    source_count: int
    profitable_source_count: int
    best_source_wallet: str | None = None
    best_source_label: str | None = None
    best_source_net_pnl_usd: Decimal | None = None
    net_without_best_source_usd: Decimal | None = None
    median_source_net_pnl_usd: Decimal | None = None
    open_position_count: int
    # Open positions without a mark price; the values with open positions need them all.
    unpriced_open_position_count: int
    open_net_pnl_usd: Decimal | None = None
    gross_profit_with_open_usd: Decimal | None = None
    gross_loss_with_open_usd: Decimal | None = None
    worst_trade_with_open_usd: Decimal | None = None


class AnalyticsPaperSourceRow(CamelModel):
    source_wallet: str
    source_label: str | None = None
    copied_entry_count: int
    missed_entry_count: int
    blocked_entry_count: int
    followed_trade_count: int
    captured_trade_count: int
    capture_rate_pct: Decimal | None = None
    closed_trade_count: int
    closed_net_pnl_usd: Decimal
    open_position_count: int
    open_margin_usd: Decimal
    open_net_pnl_usd: Decimal | None = None
    last_fill_at: datetime | None = None


class AnalyticsSkipReasonRow(CamelModel):
    reason: str
    intent: Literal["entry", "exit", "unknown"]
    outcome: Literal["missed", "blocked", "nothing_to_copy"]
    known: bool
    count: int
    pct: Decimal | None = None
    last_seen_at: datetime | None = None


class AnalyticsPaper(CamelModel):
    """One paper account over the scope's period."""

    followed_source_count: int
    open_source_count: int
    open_position_count: int
    open_margin_usd: Decimal
    copying: AnalyticsCopying
    results: AnalyticsPaperResults
    sources: list[AnalyticsPaperSourceRow]
    skip_reasons: list[AnalyticsSkipReasonRow]


class AnalyticsDiscoverySourceRow(CamelModel):
    source: str
    total: int
    discovered: int
    accepted: int
    rejected: int
    promoted: int
    # Candidates whose equity curve and trades were checked.
    backfill_succeeded: int
    # Admitted wallets that stayed in the pool for at least DURABLE_WALLET_DAYS.
    durable: int
    # Admitted wallets still in the pool, but for fewer days than that.
    undecided: int
    average_account_value_usd: Decimal | None = None
    last_seen_at: datetime | None = None


class AnalyticsFreshness(CamelModel):
    latest_wallet_fill_at: datetime | None = None
    latest_scoring_at: datetime | None = None
    # The newest point to which an enabled wallet's stored fill history is complete.
    latest_wallet_poll_at: datetime | None = None
    # Enabled wallets whose fill history has not been completed within the threshold.
    unpolled_enabled_wallet_count: int
    poll_stale_after_seconds: int
    # Enabled wallets without a fill in 24 hours; a quiet wallet is not a failed poll.
    quiet_enabled_wallet_count: int
    current_drawdown_unavailable_count: int
    generated_at: datetime


class AnalyticsResponse(CamelModel):
    overview: AnalyticsOverview
    score_averages: AnalyticsScoreAverages
    score_buckets: list[AnalyticsBucket]
    drawdown_status_buckets: list[AnalyticsBucket]
    opportunity_wallets: list[AnalyticsWalletRow]
    risk_watchlist: list[AnalyticsWalletRow]
    source_performance: list[AnalyticsSourcePerformanceRow]
    coin_performance: list[AnalyticsCoinPerformanceRow]
    scope: AnalyticsScope
    # Null when there is no paper account.
    paper: AnalyticsPaper | None = None
    freshness: AnalyticsFreshness
