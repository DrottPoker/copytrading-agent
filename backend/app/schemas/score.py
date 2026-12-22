from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.schemas.base import CamelModel


class WalletScoreRead(CamelModel):
    id: UUID
    wallet_address: str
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
    equity_return_pct: Decimal | None = None
    copy_size_ratio: Decimal | None = None
    underwater_add_ratio: Decimal | None = None
    typical_hold_hours: Decimal | None = None
    cost_coverage_ratio: Decimal | None = None
    current_drawdown_pct: Decimal | None
    open_position_stress_pct: Decimal | None
    current_drawdown_status: str
    trade_count: int
    last_24h_score: Decimal | None
    last_7d_score: Decimal | None
    last_30d_score: Decimal | None
    updated_at: datetime


class WalletScoreListResponse(CamelModel):
    items: list[WalletScoreRead]
    total: int
    limit: int
    offset: int


class WalletScoreRunResponse(CamelModel):
    total_wallets: int
    scored_wallets: int
    skipped_wallets: int
    window_days: int
    min_fills: int
    min_trades: int
    updated_at: datetime


class WalletScorePenaltyItem(CamelModel):
    key: str
    label: str
    value: Decimal
    max_value: Decimal
    active: bool
    detail: str


class WalletScoreDetailItem(CamelModel):
    key: str
    label: str
    value: Decimal | None
    value_kind: str
    score: Decimal | None
    weight: Decimal | None
    contribution: Decimal | None
    effect: str
    detail: str


class WalletScoreComponentDetail(CamelModel):
    key: str
    label: str
    score: Decimal
    weight: Decimal | None
    weighted_score: Decimal | None
    detail: str
    items: list[WalletScoreDetailItem]


class WalletScoreDetailResponse(CamelModel):
    wallet_address: str
    window_days: int
    min_trades: int
    fill_count: int
    trade_count: int
    ignored_fill_count: int
    open_trade_count: int
    liquidation_count: int
    liquidation_fill_count: int
    liquidation_event_count: int
    recency_score: Decimal
    net_pnl_usd: Decimal
    gross_profit_usd: Decimal
    current_perp_equity_usd: Decimal | None
    current_account_value_usd: Decimal | None
    current_unrealized_pnl_usd: Decimal | None
    current_margin_usage_pct: Decimal | None
    current_notional_exposure_pct: Decimal | None
    realized_drawdown_pct: Decimal | None
    max_drawdown_pct: Decimal | None = None
    equity_return_pct: Decimal | None = None
    equity_status: str = "missing"
    copy_size_ratio: Decimal | None = None
    underwater_add_ratio: Decimal | None = None
    typical_hold_hours: Decimal | None = None
    small_copy_score_cap: Decimal | None = None
    cost_coverage_ratio: Decimal | None = None
    cost_coverage_score_cap: Decimal | None = None
    sample_credibility: Decimal = Decimal("1")
    current_drawdown_pct: Decimal | None
    open_position_stress_pct: Decimal | None
    live_risk_score_cap: Decimal | None
    current_drawdown_status: str
    gross_score: Decimal
    final_score_before_cap: Decimal
    sample_cap: Decimal | None
    penalty_score: Decimal
    penalty_items: list[WalletScorePenaltyItem]
    component_details: list[WalletScoreComponentDetail]
