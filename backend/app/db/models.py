from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func, text

from app.db.base import Base


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class UpdatedAtMixin:
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class WatchedWallet(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "watched_wallets"
    __table_args__ = (
        CheckConstraint(
            "polling_tier in ('pool', 'candidate', 'active', 'cooldown')",
            name="ck_watched_wallets_polling_tier",
        ),
        Index("ix_watched_wallets_enabled_eligible", "enabled", "eligible"),
        Index("ix_watched_wallets_polling_tier", "polling_tier"),
        Index("ix_watched_wallets_last_seen_fill_at", "last_seen_fill_at"),
        Index("ix_watched_wallets_archived_at", "archived_at"),
        # Wallets without a label are not compared.
        Index("ux_watched_wallets_label", "label", unique=True),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    address: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    label: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    copy_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    polling_tier: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pool'"))
    fill_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    copy_eligibility_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_fill_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    # Pruned wallets are archived instead of deleted so selection can be evaluated later.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archive_reason: Mapped[str | None] = mapped_column(Text)
    # Hyperliquid account mode cached for scoring, since the lookup is a heavy request.
    user_abstraction: Mapped[str | None] = mapped_column(Text)
    user_abstraction_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WalletFill(Base, TimestampMixin):
    __tablename__ = "wallet_fills"
    __table_args__ = (
        CheckConstraint("side in ('buy', 'sell', 'long', 'short')", name="ck_wallet_fills_side"),
        Index("ux_wallet_fills_wallet_external", "wallet_address", "external_fill_id", unique=True),
        Index("ix_wallet_fills_wallet_timestamp", "wallet_address", "timestamp_ms"),
        Index("ix_wallet_fills_wallet_coin_timestamp", "wallet_address", "coin", "timestamp_ms"),
        Index("ix_wallet_fills_timestamp", "timestamp_ms"),
        Index("ix_wallet_fills_received_at", "received_at"),
        Index(
            "ix_wallet_fills_liquidation_wallet_timestamp",
            "wallet_address",
            "timestamp_ms",
            "id",
            postgresql_where=text("raw_json ? 'liquidation'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    external_fill_id: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    notional_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    fee_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    timestamp_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_timestamp_ms: Mapped[int | None] = mapped_column(BigInteger)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ingest_latency_ms: Mapped[int | None] = mapped_column(BigInteger)
    is_snapshot: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    raw_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class LiveCopyWork(Base, TimestampMixin, UpdatedAtMixin):
    """One durable live-copy execution item per imported source fill."""

    __tablename__ = "live_copy_work"
    __table_args__ = (
        CheckConstraint(
            "origin in ('realtime', 'snapshot_recovery', 'startup_recovery', 'periodic_recovery')",
            name="ck_live_copy_work_origin",
        ),
        CheckConstraint(
            "status in ('pending', 'processing', 'completed')",
            name="ck_live_copy_work_status",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_live_copy_work_attempt_count",
        ),
        UniqueConstraint("wallet_fill_id", name="ux_live_copy_work_wallet_fill"),
        UniqueConstraint(
            "wallet_address",
            "source_fill_id",
            name="ux_live_copy_work_wallet_source_fill",
        ),
        Index(
            "ix_live_copy_work_claim",
            "status",
            "available_at",
            "source_timestamp_ms",
        ),
        Index(
            "ix_live_copy_work_wallet_order",
            "wallet_address",
            "status",
            "source_timestamp_ms",
            "coin",
            "source_order_direction_rank",
            "source_order_position",
            "source_fill_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_fill_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("wallet_fills.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    source_fill_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_timestamp_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    source_order_direction_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    source_order_position: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    source_order_fill_id_numeric: Mapped[Decimal | None] = mapped_column(Numeric)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(Text)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class RealtimeExecutionInbox(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "realtime_execution_inbox"
    __table_args__ = (
        CheckConstraint(
            "status in ('pending', 'processing')",
            name="ck_realtime_execution_inbox_status",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_realtime_execution_inbox_attempt_count",
        ),
        Index(
            "ix_realtime_execution_inbox_claim",
            "status",
            "available_at",
            "created_at",
        ),
        Index(
            "ix_realtime_execution_inbox_wallet_created",
            "wallet_address",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)


class WalletPosition(Base):
    __tablename__ = "wallet_positions"
    __table_args__ = (
        CheckConstraint("side in ('long', 'short', 'flat')", name="ck_wallet_positions_side"),
        Index("ux_wallet_positions_wallet_coin", "wallet_address", "coin", unique=True),
        Index("ix_wallet_positions_updated_at", "updated_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    entry_price: Mapped[Decimal | None] = mapped_column(Numeric)
    position_value_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    unrealized_pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    liquidation_price: Mapped[Decimal | None] = mapped_column(Numeric)
    raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    @property
    def notional_usd(self) -> Decimal | None:
        return self.position_value_usd

    @notional_usd.setter
    def notional_usd(self, value: Decimal | None) -> None:
        self.position_value_usd = value


class ScoreRun(Base):
    __tablename__ = "score_runs"
    __table_args__ = (Index("ix_score_runs_completed", "completed_at", "id"),)
    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    operation_id: Mapped[str] = mapped_column(Text)
    cutoff_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    policy: Mapped[str] = mapped_column(Text)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ScoreRunMember(Base):
    __tablename__ = "score_run_members"
    __table_args__ = (
        Index("ix_score_run_members_wallet", "wallet_address", "run_id"),
        Index("ix_score_run_members_rank", "run_id", "pool_rank"),
    )
    run_id: Mapped[UUID] = mapped_column(ForeignKey("score_runs.id"), primary_key=True)
    wallet_address: Mapped[str] = mapped_column(Text, primary_key=True)
    score: Mapped[Decimal | None] = mapped_column(Numeric)
    pool_rank: Mapped[int | None] = mapped_column(Integer)
    admission: Mapped[str] = mapped_column(Text)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB)


class SelectionFrame(Base):
    __tablename__ = "selection_frames"
    __table_args__ = (Index("ix_selection_frames_observed", "observed_at", "id"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(Text)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB)


class WalletScore(Base):
    __tablename__ = "wallet_scores"
    history_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("score_runs.id"))
    __table_args__ = (
        CheckConstraint(
            "current_drawdown_status in ('ok', 'unavailable', 'zero_equity', 'disabled')",
            name="ck_wallet_scores_current_drawdown_status",
        ),
        Index("ix_wallet_scores_score", "score"),
        Index("ix_wallet_scores_updated_at", "updated_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    score: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    pnl_score: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    copyability_score: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    risk_score: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    consistency_score: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    recency_score: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    penalty_score: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    copyable_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    win_rate: Mapped[Decimal | None] = mapped_column(Numeric)
    profit_factor: Mapped[Decimal | None] = mapped_column(Numeric)
    # Peak-to-trough drawdown of the wallet's equity curve, None without equity history.
    max_drawdown_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    # Closed-trade drawdown relative to gross profit, kept as a fallback risk input.
    realized_drawdown_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    equity_return_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    copy_size_ratio: Mapped[Decimal | None] = mapped_column(Numeric)
    underwater_add_ratio: Mapped[Decimal | None] = mapped_column(Numeric)
    # Notional-weighted median holding time of the wallet's trades. Not a score input.
    typical_hold_hours: Mapped[Decimal | None] = mapped_column(Numeric)
    # Gross realized PnL over the modeled cost of copying the same trades.
    cost_coverage_ratio: Mapped[Decimal | None] = mapped_column(Numeric)
    current_drawdown_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    open_position_stress_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    current_drawdown_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'disabled'")
    )
    trade_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_24h_score: Mapped[Decimal | None] = mapped_column(Numeric)
    last_7d_score: Mapped[Decimal | None] = mapped_column(Numeric)
    last_30d_score: Mapped[Decimal | None] = mapped_column(Numeric)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class WalletScoreSnapshot(Base, TimestampMixin, UpdatedAtMixin):
    """Latest score per wallet and UTC day for diagnostic reports."""

    __tablename__ = "wallet_score_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "wallet_address",
            "snapshot_date",
            name="ux_wallet_score_snapshots_wallet_date",
        ),
        Index("ix_wallet_score_snapshots_date", "snapshot_date"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    score_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class WalletEquityMetric(Base):
    """Equity-curve return and drawdown from the wallet's Hyperliquid portfolio history."""

    __tablename__ = "wallet_equity_metrics"
    __table_args__ = (
        CheckConstraint(
            "status in ('ok', 'insufficient', 'unavailable')",
            name="ck_wallet_equity_metrics_status",
        ),
        CheckConstraint(
            "basis is null or basis in ('perp', 'total')",
            name="ck_wallet_equity_metrics_basis",
        ),
        Index("ix_wallet_equity_metrics_fetched_at", "fetched_at"),
    )

    wallet_address: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    basis: Mapped[str | None] = mapped_column(Text)
    window_start_ms: Mapped[int | None] = mapped_column(BigInteger)
    window_end_ms: Mapped[int | None] = mapped_column(BigInteger)
    return_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    max_drawdown_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    average_account_value_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    latest_account_value_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    point_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class WalletMonitoringStat(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "wallet_monitoring_stats"
    __table_args__ = (
        CheckConstraint(
            "total_monitored_seconds >= 0",
            name="ck_wallet_monitoring_stats_total_non_negative",
        ),
        Index(
            "ix_wallet_monitoring_stats_current_started",
            "current_monitoring_started_at",
        ),
        Index("ix_wallet_monitoring_stats_last_monitored", "last_monitored_at"),
    )

    wallet_address: Mapped[str] = mapped_column(Text, primary_key=True)
    first_monitored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    current_monitoring_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_monitored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    total_monitored_seconds: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )


class ActiveCopyWallet(Base, TimestampMixin):
    __tablename__ = "active_copy_wallets"
    __table_args__ = (
        CheckConstraint(
            "status in ('active', 'exit_only', 'promotion_pending', 'inactive')",
            name="ck_active_copy_wallets_status",
        ),
        Index("ix_active_copy_wallets_status_rank", "status", "rank"),
        Index("ix_active_copy_wallets_has_realtime_slot", "has_realtime_slot"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    desired_rank: Mapped[int | None] = mapped_column(Integer)
    score: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    activated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False)
    has_realtime_slot: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    blocked_by_wallet_address: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CopySignal(Base, TimestampMixin):
    __tablename__ = "copy_signals"
    __table_args__ = (
        CheckConstraint(
            "action in ('open', 'add', 'reduce', 'close', 'flip', 'unknown')",
            name="ck_copy_signals_action",
        ),
        CheckConstraint(
            "decision in ('copy', 'skip', 'exit', 'observe')", name="ck_copy_signals_decision"
        ),
        CheckConstraint(
            "mode in ('monitor', 'paper', 'live_small', 'full_live')",
            name="ck_copy_signals_mode",
        ),
        Index("ix_copy_signals_source_created", "source_wallet", "created_at"),
        Index("ix_copy_signals_decision_created", "decision", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str | None] = mapped_column(Text)
    source_price: Mapped[Decimal | None] = mapped_column(Numeric)
    observed_price: Mapped[Decimal | None] = mapped_column(Numeric)
    price_drift_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    skip_reason: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    raw_event_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    source_timestamp_ms: Mapped[int | None] = mapped_column(BigInteger)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decision_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class CopyTrade(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "copy_trades"
    __table_args__ = (
        CheckConstraint("mode in ('paper', 'live_small', 'full_live')", name="ck_copy_trades_mode"),
        CheckConstraint(
            "status in ('open', 'closing', 'closed', 'cancelled', 'error')",
            name="ck_copy_trades_status",
        ),
        CheckConstraint("side in ('long', 'short')", name="ck_copy_trades_side"),
        Index("ix_copy_trades_status_opened", "status", "opened_at"),
        Index("ix_copy_trades_source_status", "source_wallet", "status"),
        Index("ix_copy_trades_coin_status", "coin", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    source_entry_price: Mapped[Decimal | None] = mapped_column(Numeric)
    our_entry_price: Mapped[Decimal | None] = mapped_column(Numeric)
    source_exit_price: Mapped[Decimal | None] = mapped_column(Numeric)
    our_exit_price: Mapped[Decimal | None] = mapped_column(Numeric)
    size_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    risk_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    pnl_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    entry_signal_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("copy_signals.id", ondelete="SET NULL"),
    )
    exit_signal_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("copy_signals.id", ondelete="SET NULL"),
    )
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SourceTradeLink(Base, TimestampMixin):
    __tablename__ = "source_trade_links"
    __table_args__ = (
        CheckConstraint(
            "link_type in ('entry', 'add', 'reduce', 'close', 'flip')",
            name="ck_source_trade_links_link_type",
        ),
        Index("ix_source_trade_links_source_fill", "source_wallet", "source_fill_id"),
        Index("ix_source_trade_links_copy_trade_id", "copy_trade_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    source_fill_id: Mapped[str | None] = mapped_column(Text)
    copy_trade_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("copy_trades.id", ondelete="CASCADE"),
        nullable=False,
    )
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    link_type: Mapped[str] = mapped_column(Text, nullable=False)


class SourceTrade(Base, UpdatedAtMixin):
    __tablename__ = "source_trades"
    __table_args__ = (
        CheckConstraint(
            "status in ('open', 'closed')",
            name="ck_source_trades_status",
        ),
        CheckConstraint("side in ('long', 'short')", name="ck_source_trades_side"),
        UniqueConstraint("trade_key", name="ux_source_trades_trade_key"),
        Index("ix_source_trades_wallet_closed", "wallet_address", "closed_at_ms"),
        Index("ix_source_trades_wallet_status", "wallet_address", "status"),
        Index("ix_source_trades_wallet_coin", "wallet_address", "coin"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    trade_key: Mapped[str] = mapped_column(Text, nullable=False)
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    opened_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    closed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    entry_size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    closed_size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    remaining_size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    entry_notional_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    close_notional_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    average_entry_price: Mapped[Decimal | None] = mapped_column(Numeric)
    average_exit_price: Mapped[Decimal | None] = mapped_column(Numeric)
    realized_pnl_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    net_pnl_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    entry_fill_count: Mapped[int] = mapped_column(Integer, nullable=False)
    close_fill_count: Mapped[int] = mapped_column(Integer, nullable=False)
    has_liquidation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    liquidation_fill_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    liquidation_notional_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    # Entry notional added while the position was underwater (averaging down).
    underwater_add_notional_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )


class SourceTradeSyncState(Base):
    __tablename__ = "source_trade_sync_states"

    wallet_address: Mapped[str] = mapped_column(Text, primary_key=True)
    fill_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    fill_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_fill_timestamp_ms: Mapped[int | None] = mapped_column(BigInteger)
    unmatched_close_fill_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    preexisting_open_fill_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class SourceTradeIgnoredFill(Base):
    __tablename__ = "source_trade_ignored_fills"
    __table_args__ = (
        CheckConstraint(
            "reason in ('unmatched_close', 'preexisting_open')",
            name="ck_source_trade_ignored_fills_reason",
        ),
        UniqueConstraint(
            "wallet_address",
            "external_fill_id",
            "reason",
            name="ux_source_trade_ignored_fills_wallet_external_reason",
        ),
        Index("ix_source_trade_ignored_fills_wallet_timestamp", "wallet_address", "timestamp_ms"),
        Index("ix_source_trade_ignored_fills_reason", "reason"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    external_fill_id: Mapped[str] = mapped_column(Text, nullable=False)
    timestamp_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class RiskEvent(Base, TimestampMixin):
    __tablename__ = "risk_events"
    __table_args__ = (
        CheckConstraint(
            "severity in ('info', 'warning', 'critical')", name="ck_risk_events_severity"
        ),
        Index("ix_risk_events_type_created", "event_type", "created_at"),
        Index("ix_risk_events_severity_created", "severity", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class DiscoveryImportRun(Base):
    __tablename__ = "discovery_import_runs"
    __table_args__ = (
        CheckConstraint(
            "status in ('running', 'succeeded', 'failed')",
            name="ck_discovery_import_runs_status",
        ),
        Index("ix_discovery_import_runs_source_started", "source", "started_at"),
        Index("ix_discovery_import_runs_status_started", "status", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'running'"))
    requested_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    fetched_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    inserted_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    run_metadata: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DiscoveryWalletCandidate(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "discovery_wallet_candidates"
    __table_args__ = (
        CheckConstraint(
            "status in ('discovered', 'accepted', 'rejected', 'promoted', 'ignored')",
            name="ck_discovery_wallet_candidates_status",
        ),
        CheckConstraint(
            "account_role in ('master', 'subaccount', 'vault', 'vault_leader', 'unknown')",
            name="ck_discovery_wallet_candidates_account_role",
        ),
        CheckConstraint(
            "backfill_status in ('not_started', 'running', 'succeeded', 'failed')",
            name="ck_discovery_wallet_candidates_backfill_status",
        ),
        UniqueConstraint("source", "wallet_address", name="ux_discovery_candidates_source_wallet"),
        Index("ix_discovery_candidates_wallet", "wallet_address"),
        Index("ix_discovery_candidates_source_rank", "source", "source_rank"),
        Index("ix_discovery_candidates_source_status", "source", "status"),
        Index("ix_discovery_candidates_status_last_seen", "status", "last_seen_at"),
        Index("ix_discovery_candidates_backfill_status", "backfill_status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    wallet_address: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_rank: Mapped[int | None] = mapped_column(Integer)
    source_label: Mapped[str | None] = mapped_column(Text)
    source_cohort: Mapped[str | None] = mapped_column(Text)
    source_account_value_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    source_pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    source_roi_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    source_copy_score: Mapped[Decimal | None] = mapped_column(Numeric)
    account_role: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'unknown'")
    )
    parent_address: Mapped[str | None] = mapped_column(Text)
    subaccount_name: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'discovered'"))
    fail_reason: Mapped[str | None] = mapped_column(Text)
    last_import_run_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    backfill_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'not_started'")
    )
    backfill_error: Mapped[str | None] = mapped_column(Text)
    # The end of the fetched fill window, not the time of the backfill.
    last_backfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the wallet was last admitted to the pool.
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    backfill_fetched_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    backfill_inserted_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    backfill_duplicate_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    fill_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    closed_trade_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    open_trade_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    ignored_fill_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    net_pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    profit_factor: Mapped[Decimal | None] = mapped_column(Numeric)
    win_rate: Mapped[Decimal | None] = mapped_column(Numeric)
    max_drawdown_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    average_trade_notional_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    last_trade_time_ms: Mapped[int | None] = mapped_column(BigInteger)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    @property
    def account_value(self) -> Decimal | None:
        return self.source_account_value_usd

    @account_value.setter
    def account_value(self, value: Decimal | None) -> None:
        self.source_account_value_usd = value

    @property
    def source_pnl(self) -> Decimal | None:
        return self.source_pnl_usd

    @source_pnl.setter
    def source_pnl(self, value: Decimal | None) -> None:
        self.source_pnl_usd = value

    @property
    def source_roi(self) -> Decimal | None:
        return self.source_roi_pct

    @source_roi.setter
    def source_roi(self, value: Decimal | None) -> None:
        self.source_roi_pct = value


class DiscoverySubaccountCheck(Base):
    """When discovery last listed a leaderboard master's subaccounts."""

    __tablename__ = "discovery_subaccount_checks"

    master_address: Mapped[str] = mapped_column(Text, primary_key=True)
    subaccount_count: Mapped[int] = mapped_column(Integer, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class JobLock(Base):
    __tablename__ = "job_locks"
    __table_args__ = (Index("ix_job_locks_locked_until", "locked_until"),)

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    owner: Mapped[str] = mapped_column(Text, nullable=False)
    locked_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TradingAccount(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_accounts"
    __table_args__ = (
        CheckConstraint("account_type in ('paper', 'live')", name="ck_trading_accounts_type"),
        CheckConstraint(
            "status in ('disabled', 'enabled', 'exit_only')",
            name="ck_trading_accounts_status",
        ),
        CheckConstraint(
            "network in ('mainnet', 'testnet')",
            name="ck_trading_accounts_network",
        ),
        CheckConstraint(
            "lifecycle_version >= 0",
            name="ck_trading_accounts_lifecycle_version",
        ),
        UniqueConstraint(
            "key",
            "account_type",
            name="ux_trading_accounts_key_type",
        ),
        Index("ix_trading_accounts_type_status", "account_type", "status"),
    )

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    account_type: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'disabled'"))
    network: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'testnet'"))
    wallet_address: Mapped[str | None] = mapped_column(Text)
    vault_address: Mapped[str | None] = mapped_column(Text)
    starting_balance_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    cash_balance_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    equity_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lifecycle_version: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        server_default=text("0"),
    )
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    status_reason: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Each loss limit measures from its own restart once a start reviewed its breach.
    daily_loss_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    weekly_loss_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    drawdown_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    config_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


Index(
    "ux_trading_accounts_live_active_route",
    TradingAccount.network,
    func.lower(func.btrim(TradingAccount.wallet_address)),
    func.coalesce(func.lower(func.btrim(TradingAccount.vault_address)), text("''")),
    unique=True,
    postgresql_where=text(
        "account_type = 'live' and archived_at is null "
        "and wallet_address is not null and btrim(wallet_address) <> ''"
    ),
)


class TradingReconciliationRun(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_reconciliation_runs"
    __table_args__ = (
        CheckConstraint(
            "status in ('running', 'complete', 'partial', 'failed')",
            name="ck_trading_reconciliation_runs_status",
        ),
        Index(
            "ix_trading_reconciliation_runs_account_started",
            "account_key",
            "started_at",
        ),
        Index("ix_trading_reconciliation_runs_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(
        Text,
        ForeignKey("trading_accounts.key", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'running'"))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    components: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    fetched_fills: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    inserted_fills: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_orders: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    open_positions: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    removed_positions: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    error: Mapped[str | None] = mapped_column(Text)


class TradingPosition(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_positions"
    __table_args__ = (
        CheckConstraint("account_type in ('paper', 'live')", name="ck_trading_positions_type"),
        CheckConstraint("side in ('long', 'short')", name="ck_trading_positions_side"),
        CheckConstraint(
            "margin_mode in ('cross', 'isolated')",
            name="ck_trading_positions_margin_mode",
        ),
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_trading_positions_account_key_type_trading_accounts",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "account_key",
            "source_wallet",
            "coin",
            name="ux_trading_positions_account_source_coin",
        ),
        Index("ix_trading_positions_account", "account_key"),
        Index("ix_trading_positions_source", "source_wallet"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    notional_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    leverage: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("1"))
    margin_mode: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'cross'"),
    )
    margin_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    source_lifecycle_timestamp_ms: Mapped[int | None] = mapped_column(BigInteger)
    source_lifecycle_direction_rank: Mapped[int | None] = mapped_column(Integer)
    source_lifecycle_position: Mapped[Decimal | None] = mapped_column(Numeric)
    source_lifecycle_fill_id_numeric: Mapped[Decimal | None] = mapped_column(Numeric)
    source_lifecycle_fill_id: Mapped[str | None] = mapped_column(Text)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TradingOrder(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_orders"
    __table_args__ = (
        CheckConstraint("account_type in ('paper', 'live')", name="ck_trading_orders_type"),
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_trading_orders_account_key_type_trading_accounts",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "action in ('open', 'add', 'reduce', 'close', 'flip_close', 'flip_open')",
            name="ck_trading_orders_action",
        ),
        CheckConstraint("side in ('long', 'short')", name="ck_trading_orders_side"),
        CheckConstraint(
            "margin_mode in ('cross', 'isolated')",
            name="ck_trading_orders_margin_mode",
        ),
        CheckConstraint(
            "status in ("
            "'planned', 'ready', 'submitting', 'uncertain', 'submitted', 'accepted', "
            "'rejected', 'partially_filled', 'filled', 'canceled', 'failed'"
            ")",
            name="ck_trading_orders_status",
        ),
        UniqueConstraint("client_order_id", name="ux_trading_orders_client_order_id"),
        UniqueConstraint(
            "account_key",
            "source_wallet",
            "source_fill_id",
            "sequence_index",
            name="ux_trading_orders_account_source_fill_sequence",
        ),
        Index("ix_trading_orders_account_created", "account_key", "created_at"),
        Index("ix_trading_orders_source_created", "source_wallet", "created_at"),
        Index("ix_trading_orders_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    source_fill_id: Mapped[str] = mapped_column(Text, nullable=False)
    sequence_index: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    client_order_id: Mapped[str] = mapped_column(Text, nullable=False)
    exchange_order_id: Mapped[str | None] = mapped_column(Text)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    is_buy: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reduce_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    order_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'ioc'"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'planned'"))
    requested_size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    requested_notional_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    margin_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    leverage: Mapped[Decimal | None] = mapped_column(Numeric)
    margin_mode: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'cross'"),
    )
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric)
    average_fill_price: Mapped[Decimal | None] = mapped_column(Numeric)
    filled_size: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    filled_notional_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LiveCopySourceState(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "live_copy_source_states"
    __table_args__ = (
        CheckConstraint(
            "account_type = 'live'",
            name="ck_live_copy_source_states_account_type",
        ),
        CheckConstraint(
            "status in ('baseline_pending', 'active', 'inactive')",
            name="ck_live_copy_source_states_status",
        ),
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_live_copy_source_states_account_key_type",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_live_copy_source_states_status_baseline",
            "status",
            "baseline_completed_at",
        ),
    )

    account_key: Mapped[str] = mapped_column(Text, primary_key=True)
    source_wallet: Mapped[str] = mapped_column(Text, primary_key=True)
    account_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'live'"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'baseline_pending'"),
    )
    entry_eligible: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    activated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    baseline_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    baseline_source_timestamp_ms: Mapped[int | None] = mapped_column(BigInteger)
    baseline_fill_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    scan_high_water_timestamp_ms: Mapped[int | None] = mapped_column(BigInteger)
    scan_high_water_coin: Mapped[str | None] = mapped_column(Text)
    scan_high_water_direction_rank: Mapped[int | None] = mapped_column(Integer)
    scan_high_water_position: Mapped[Decimal | None] = mapped_column(Numeric)
    scan_high_water_fill_id_numeric: Mapped[Decimal | None] = mapped_column(Numeric)
    scan_high_water_fill_id: Mapped[str | None] = mapped_column(Text)
    preexisting_markets: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )


class LiveCopyFillState(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "live_copy_fill_states"
    __table_args__ = (
        CheckConstraint(
            "account_type = 'live'",
            name="ck_live_copy_fill_states_account_type",
        ),
        CheckConstraint(
            "action in ('open', 'add', 'reduce', 'close', 'flip_close', 'flip_open')",
            name="ck_live_copy_fill_states_action",
        ),
        CheckConstraint(
            "side in ('long', 'short')",
            name="ck_live_copy_fill_states_side",
        ),
        CheckConstraint(
            "origin in ('realtime', 'snapshot_recovery', 'startup_recovery', 'periodic_recovery')",
            name="ck_live_copy_fill_states_origin",
        ),
        CheckConstraint(
            "outcome in ('pending', 'retryable', 'order', 'terminal_skip', 'baseline_ignored')",
            name="ck_live_copy_fill_states_outcome",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_live_copy_fill_states_attempt_count",
        ),
        CheckConstraint(
            "expected_part_count > 0",
            name="ck_live_copy_fill_states_expected_part_count",
        ),
        CheckConstraint(
            "plan_version > 0",
            name="ck_live_copy_fill_states_plan_version",
        ),
        CheckConstraint(
            "not fill_complete or outcome in ('order', 'terminal_skip', 'baseline_ignored')",
            name="ck_live_copy_fill_states_complete_outcome",
        ),
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_live_copy_fill_states_account_key_type",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["account_key", "source_wallet"],
            ["live_copy_source_states.account_key", "live_copy_source_states.source_wallet"],
            name="fk_live_copy_fill_states_source_state",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["trading_order_id"],
            ["trading_orders.id"],
            name="fk_live_copy_fill_states_trading_order",
            ondelete="SET NULL",
        ),
        UniqueConstraint(
            "account_key",
            "source_wallet",
            "source_fill_id",
            "sequence_index",
            name="ux_live_copy_fill_states_account_source_fill_sequence",
        ),
        Index(
            "ix_live_copy_fill_states_source_recovery",
            "account_key",
            "source_wallet",
            "fill_complete",
            "next_attempt_at",
            "source_timestamp_ms",
            "source_fill_id",
        ),
        Index(
            "ix_live_copy_fill_states_due",
            "outcome",
            "next_attempt_at",
        ),
        Index("ix_live_copy_fill_states_recent_updated", "updated_at"),
        Index("ix_live_copy_fill_states_trading_order", "trading_order_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'live'"),
    )
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    source_fill_id: Mapped[str] = mapped_column(Text, nullable=False)
    sequence_index: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    expected_part_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    plan_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    source_timestamp_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_order_direction_rank: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    source_order_position: Mapped[Decimal] = mapped_column(
        Numeric,
        nullable=False,
        server_default=text("0"),
    )
    source_order_fill_id_numeric: Mapped[Decimal | None] = mapped_column(Numeric)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'pending'"),
    )
    reason: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fill_complete: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    trading_order_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))


class TradingOrderDispatch(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_order_dispatches"
    execution_trace: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    __table_args__ = (
        CheckConstraint(
            "status in ('pending', 'dispatching', 'uncertain', 'completed', 'canceled')",
            name="ck_trading_order_dispatches_status",
        ),
        CheckConstraint(
            "attempt_number > 0",
            name="ck_trading_order_dispatches_attempt_number",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_trading_order_dispatches_attempt_count",
        ),
        CheckConstraint(
            "status_lookup_count >= 0",
            name="ck_trading_order_dispatches_status_lookup_count",
        ),
        UniqueConstraint(
            "order_id",
            "attempt_number",
            name="ux_trading_order_dispatches_order_attempt",
        ),
        UniqueConstraint(
            "client_order_id",
            name="ux_trading_order_dispatches_client_order_id",
        ),
        Index(
            "ix_trading_order_dispatches_status_available",
            "status",
            "available_at",
        ),
        Index(
            "ix_trading_order_dispatches_account_created",
            "account_key",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("trading_orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    client_order_id: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    dispatch_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    exchange_status: Mapped[str | None] = mapped_column(Text)
    exchange_error_code: Mapped[str | None] = mapped_column(Text)
    exchange_error_message: Mapped[str | None] = mapped_column(Text)
    exchange_response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status_lookup_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    last_status_lookup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status_lookup_error: Mapped[str | None] = mapped_column(Text)
    last_status_response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class TradingCloseAllOperation(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_close_all_operations"
    __table_args__ = (
        CheckConstraint(
            "status in ('pending', 'running', 'partially_completed', 'completed', 'failed')",
            name="ck_trading_close_all_operations_status",
        ),
        Index(
            "ix_trading_close_all_operations_account_created",
            "account_key",
            "created_at",
        ),
        Index("ix_trading_close_all_operations_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(
        Text,
        ForeignKey("trading_accounts.key", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class TradingCloseAllItem(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "trading_close_all_items"
    __table_args__ = (
        CheckConstraint(
            "status in ('pending', 'submitting', 'uncertain', 'completed', 'failed', 'skipped')",
            name="ck_trading_close_all_items_status",
        ),
        UniqueConstraint(
            "operation_id",
            "position_id",
            name="ux_trading_close_all_items_operation_position",
        ),
        Index("ix_trading_close_all_items_operation", "operation_id"),
        Index("ix_trading_close_all_items_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    operation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("trading_close_all_operations.id", ondelete="CASCADE"),
        nullable=False,
    )
    position_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    order_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("trading_orders.id", ondelete="SET NULL"),
    )
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)


class TradingFill(Base, TimestampMixin):
    __tablename__ = "trading_fills"
    __table_args__ = (
        CheckConstraint("account_type in ('paper', 'live')", name="ck_trading_fills_type"),
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_trading_fills_account_key_type_trading_accounts",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "action in ('open', 'add', 'reduce', 'close', 'flip_close', 'flip_open')",
            name="ck_trading_fills_action",
        ),
        CheckConstraint("side in ('long', 'short')", name="ck_trading_fills_side"),
        UniqueConstraint("exchange_fill_id", name="ux_trading_fills_exchange_fill_id"),
        Index("ix_trading_fills_account_filled", "account_key", "filled_at"),
        Index("ix_trading_fills_source_filled", "source_wallet", "filled_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    order_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("trading_orders.id", ondelete="SET NULL"),
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    source_fill_id: Mapped[str | None] = mapped_column(Text)
    sequence_index: Mapped[int | None] = mapped_column(Integer)
    exchange_fill_id: Mapped[str | None] = mapped_column(Text)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    notional_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    @property
    def is_liquidation(self) -> bool:
        return isinstance(self.raw_payload, dict) and "liquidation" in self.raw_payload


class TradingFundingPayment(Base, TimestampMixin):
    __tablename__ = "trading_funding_payments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_trading_funding_payments_account_key_type_trading_accounts",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "account_type = 'live'",
            name="ck_trading_funding_payments_live",
        ),
        UniqueConstraint(
            "account_key",
            "exchange_event_id",
            name="ux_trading_funding_payments_account_event",
        ),
        Index(
            "ix_trading_funding_payments_account_occurred",
            "account_key",
            "occurred_at",
        ),
        Index(
            "ix_trading_funding_payments_account_coin_occurred",
            "account_key",
            "coin",
            "occurred_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'live'"))
    exchange_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    funding_rate: Mapped[Decimal | None] = mapped_column(Numeric)
    position_size: Mapped[Decimal | None] = mapped_column(Numeric)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class TradingAccountCashFlow(Base, TimestampMixin):
    __tablename__ = "trading_account_cash_flows"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_trading_account_cash_flows_account_key_type_trading_accounts",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "account_type = 'live'",
            name="ck_trading_account_cash_flows_live",
        ),
        CheckConstraint(
            "amount_usd <> 0",
            name="ck_trading_account_cash_flows_nonzero",
        ),
        UniqueConstraint(
            "account_key",
            "exchange_event_id",
            name="ux_trading_account_cash_flows_account_event",
        ),
        Index(
            "ix_trading_account_cash_flows_account_occurred",
            "account_key",
            "occurred_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'live'"))
    exchange_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    flow_type: Mapped[str] = mapped_column(Text, nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class TradingAccountPerformanceSnapshot(Base, TimestampMixin):
    __tablename__ = "trading_account_performance_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key", "account_type"],
            ["trading_accounts.key", "trading_accounts.account_type"],
            name="fk_trading_account_performance_account_type",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "account_type = 'live'",
            name="ck_trading_account_performance_snapshots_live",
        ),
        CheckConstraint(
            "equity_usd >= 0",
            name="ck_trading_account_performance_snapshots_equity",
        ),
        CheckConstraint(
            "performance_index >= 0",
            name="ck_trading_account_performance_snapshots_index",
        ),
        UniqueConstraint(
            "account_key",
            "recorded_at",
            name="ux_trading_account_performance_snapshots_account_recorded",
        ),
        Index(
            "ix_trading_account_performance_snapshots_account_recorded",
            "account_key",
            "recorded_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'live'"))
    equity_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    period_external_flow_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    net_external_flows_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    trading_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    period_return_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    time_weighted_return_pct: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    performance_index: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("1")
    )
    tracking_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_baseline: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class PaperTradingAccount(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "paper_trading_accounts"

    account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), unique=True, server_default=text("gen_random_uuid()")
    )
    balance_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ledger_blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valuation_issue: Mapped[str | None] = mapped_column(Text)
    valuation_issue_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_marked_equity_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    last_marked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    starting_balance_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    cash_balance_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    equity_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    # Signed funding: positive when the account received funding.
    funding_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Set when a loss limit trips, like a live account going exit-only.
    exit_only_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exit_only_reason: Mapped[str | None] = mapped_column(Text)
    # Highest marked equity since the last balance reset or drawdown restart;
    # snapshots are pruned, the peak is not.
    peak_equity_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    # Each loss limit measures from its own restart once a start reviewed its breach.
    daily_loss_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    weekly_loss_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    drawdown_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A reset keeps the fills, so account statistics count only fills after it.
    balance_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the account was last started. It copies entries from here on only,
    # like a live account from its Start.
    copy_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    config_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # The app version and copy policy the trading worker decides with, and when
    # the account moved onto that policy.
    app_version: Mapped[str | None] = mapped_column(Text)
    policy_fingerprint: Mapped[str | None] = mapped_column(Text)
    policy_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Copy rules an experiment account changes on purpose, fixed when it is
    # created; SQL NULL follows the live rules. See app.services.paper_experiments.
    experiment_rules: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class CopyPolicy(Base):
    """A copy policy the trading worker ran: the engine version and settings it fingerprints."""

    __tablename__ = "copy_policies"

    fingerprint: Mapped[str] = mapped_column(Text, primary_key=True)
    engine_version: Mapped[str] = mapped_column(Text, nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    first_app_version: Mapped[str] = mapped_column(Text, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PaperExecutionEvent(Base):
    __tablename__ = "paper_execution_events"
    __table_args__ = (Index("ix_paper_execution_epoch", "account_key", "balance_epoch", "id"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_key: Mapped[str] = mapped_column(Text)
    balance_epoch: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)


class PaperAttributionPoint(Base):
    __tablename__ = "paper_attribution_points"
    __table_args__ = (
        Index("ix_paper_attribution_epoch", "account_key", "balance_epoch", "observed_at", "id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_key: Mapped[str] = mapped_column(Text)
    balance_epoch: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    policy: Mapped[str | None] = mapped_column(Text)
    boundary: Mapped[bool] = mapped_column(Boolean)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB)


class PaperAccountEquitySnapshot(Base):
    """Marked-to-market paper equity used for the paper account loss limits.

    Each snapshot also keeps the long and short exposure at mark and the BTC price,
    so net exposure over time can be read next to the market it leaned into.
    Snapshots from before these were recorded have them null.
    """

    __tablename__ = "paper_account_equity_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key"],
            ["paper_trading_accounts.key"],
            ondelete="CASCADE",
            name="fk_paper_account_equity_snapshots_account",
        ),
        CheckConstraint("equity_usd >= 0", name="ck_paper_account_equity_snapshots_equity"),
        CheckConstraint(
            "(long_notional_usd is null or long_notional_usd >= 0) "
            "and (short_notional_usd is null or short_notional_usd >= 0)",
            name="ck_paper_account_equity_snapshots_exposure",
        ),
        CheckConstraint(
            "btc_price is null or btc_price > 0",
            name="ck_paper_account_equity_snapshots_btc_price",
        ),
        Index("ix_paper_account_equity_snapshots_account_recorded", "account_key", "recorded_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    equity_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    long_notional_usd: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    short_notional_usd: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    btc_price: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PaperFundingPayment(Base, TimestampMixin):
    """One hourly funding payment of a paper position, unique per position and hour."""

    __tablename__ = "paper_funding_payments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key"],
            ["paper_trading_accounts.key"],
            name="fk_paper_funding_payments_account",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "position_id",
            "funding_time",
            name="ux_paper_funding_payments_position_time",
        ),
        Index("ix_paper_funding_payments_account_time", "account_key", "funding_time"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    position_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    funding_rate: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)


class PaperCopyAllocation(Base, UpdatedAtMixin):
    __tablename__ = "paper_copy_allocations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key"],
            ["paper_trading_accounts.key"],
            name="fk_paper_copy_allocations_account",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "account_key",
            "source_wallet",
            name="ux_paper_copy_allocations_account_source",
        ),
        Index("ix_paper_copy_allocations_account_rank", "account_key", "rank"),
        Index("ix_paper_copy_allocations_source", "source_wallet"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    score: Mapped[Decimal | None] = mapped_column(Numeric)
    allocation_pct: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    allocation_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    max_total_allocation_pct: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class PaperRiskQuote(Base):
    __tablename__ = "paper_risk_quotes"
    coin: Mapped[str] = mapped_column(Text, primary_key=True)
    dex: Mapped[str] = mapped_column(Text)
    asset_id: Mapped[int | None] = mapped_column(Integer)
    collateral_token: Mapped[int | None] = mapped_column(Integer)
    mid: Mapped[Decimal | None] = mapped_column(Numeric)
    mark: Mapped[Decimal | None] = mapped_column(Numeric)
    oracle: Mapped[Decimal | None] = mapped_column(Numeric)
    funding_rate: Mapped[Decimal | None] = mapped_column(Numeric)
    source_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    tiers: Mapped[list[list[str]]] = mapped_column(JSONB)


class PaperFundingHour(Base):
    __tablename__ = "paper_funding_hours"
    coin: Mapped[str] = mapped_column(Text, primary_key=True)
    boundary: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    oracle: Mapped[Decimal | None] = mapped_column(Numeric)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rate: Mapped[Decimal | None] = mapped_column(Numeric)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PaperFundingExposure(Base):
    __tablename__ = "paper_funding_exposures"
    __table_args__ = (
        Index(
            "ix_paper_due_market",
            "coin",
            "boundary",
            postgresql_where=text("status IN ('pending','captured')"),
        ),
    )
    position_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    boundary: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    account_key: Mapped[str] = mapped_column(ForeignKey("paper_trading_accounts.key"))
    epoch: Mapped[int] = mapped_column(BigInteger)
    source_wallet: Mapped[str] = mapped_column(Text)
    coin: Mapped[str] = mapped_column(Text)
    side: Mapped[str] = mapped_column(Text)
    size: Mapped[Decimal] = mapped_column(Numeric)
    retained_fraction: Mapped[Decimal] = mapped_column(Numeric, server_default=text("1"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'captured'"))


class PaperBookDepth(Base):
    __tablename__ = "paper_book_depth"
    account_key: Mapped[str] = mapped_column(
        ForeignKey("paper_trading_accounts.key"), primary_key=True
    )
    coin: Mapped[str] = mapped_column(Text, primary_key=True)
    exchange_ms: Mapped[int | None] = mapped_column(BigInteger)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bids: Mapped[list[list[str]]] = mapped_column(JSONB, server_default=text("'[]'"))
    asks: Mapped[list[list[str]]] = mapped_column(JSONB, server_default=text("'[]'"))
    depleted_orders: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    unpriced_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    unpriced_ms: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))


class PaperPosition(Base, TimestampMixin, UpdatedAtMixin):
    manual_close_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __tablename__ = "paper_positions"
    origin_policy: Mapped[str | None] = mapped_column(Text)
    simulated_open_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_funding_usd: Mapped[Decimal] = mapped_column(Numeric, server_default=text("0"))
    funding_through: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key"],
            ["paper_trading_accounts.key"],
            name="fk_paper_positions_account",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("side in ('long', 'short')", name="ck_paper_positions_side"),
        CheckConstraint(
            "margin_mode in ('cross', 'isolated')",
            name="ck_paper_positions_margin_mode",
        ),
        UniqueConstraint(
            "account_key",
            "source_wallet",
            "coin",
            name="ux_paper_positions_account_source_coin",
        ),
        Index("ix_paper_positions_account", "account_key"),
        Index("ix_paper_positions_source", "source_wallet"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    notional_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    leverage: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("1"))
    margin_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    # Copied from the source, it decides how the simulator liquidates the position.
    margin_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'cross'"))
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    funding_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # When recovery first saw the source without this position, as live marks it.
    source_flat_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set by paper experiment rules only: the copy joined a position the source
    # held before it was copied, so its adds copy their own size only.
    joined_preexisting: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # When the experiment time limit first saw the source reduce only; null
    # while the source may open and grow copies.
    source_retained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PaperCopyFill(Base, TimestampMixin):
    __tablename__ = "paper_copy_fills"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_key"],
            ["paper_trading_accounts.key"],
            name="fk_paper_copy_fills_account",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "ix_paper_retry_position",
            "retry_position_id",
            postgresql_where=text("retry_position_id IS NOT NULL"),
        ),
        Index(
            "ix_paper_retry_source",
            "source_wallet",
            "created_at",
            "id",
            postgresql_where=text("retry_position_id IS NOT NULL"),
        ),
        CheckConstraint(
            "action in ("
            "'open', 'add', 'reduce', 'close', 'flip_close', 'flip_open', 'skip', 'liquidation'"
            ")",
            name="ck_paper_copy_fills_action",
        ),
        CheckConstraint(
            "planned_action is null or "
            "planned_action in ('open', 'close', 'flip_close', 'flip_open')",
            name="ck_paper_copy_fills_planned_action",
        ),
        CheckConstraint("side in ('long', 'short')", name="ck_paper_copy_fills_side"),
        UniqueConstraint(
            "account_key",
            "source_wallet",
            "source_fill_id",
            "sequence_index",
            name="ux_paper_copy_fills_account_source_fill_sequence",
        ),
        Index("ix_paper_copy_fills_account_filled", "account_key", "filled_at"),
        Index("ix_paper_copy_fills_source_filled", "source_wallet", "filled_at"),
        Index(
            "ux_paper_pending_opening",
            "account_key",
            "source_wallet",
            "coin",
            unique=True,
            postgresql_where=text("pending_entry_until IS NOT NULL"),
        ),
        Index("ix_paper_copy_fills_skipped_reason", "skipped_reason"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    balance_epoch: Mapped[int | None] = mapped_column(BigInteger)
    activation_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_entry_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_size: Mapped[Decimal | None] = mapped_column(Numeric)
    retry_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_position_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("paper_positions.id", ondelete="SET NULL")
    )
    account_key: Mapped[str] = mapped_column(Text, nullable=False)
    source_wallet: Mapped[str] = mapped_column(Text, nullable=False)
    source_fill_id: Mapped[str] = mapped_column(Text, nullable=False)
    sequence_index: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    coin: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    # What the copy engine planned for this source fill part, kept on skips so
    # analytics can tell a missed entry from a skipped exit; null for paper
    # liquidations and source fills the engine could not plan.
    planned_action: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal | None] = mapped_column(Numeric)
    size: Mapped[Decimal | None] = mapped_column(Numeric)
    notional_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    leverage: Mapped[Decimal | None] = mapped_column(Numeric)
    margin_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    fee_usd: Mapped[Decimal] = mapped_column(Numeric, nullable=False, server_default=text("0"))
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric, nullable=False, server_default=text("0")
    )
    source_price: Mapped[Decimal | None] = mapped_column(Numeric)
    source_size: Mapped[Decimal | None] = mapped_column(Numeric)
    source_notional_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    source_perp_equity_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    source_exposure_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    allocation_pct: Mapped[Decimal | None] = mapped_column(Numeric)
    allocation_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    skipped_reason: Mapped[str | None] = mapped_column(Text)
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # The app version and copy policy the fill was decided under; null for
    # fills from before policies were recorded.
    app_version: Mapped[str | None] = mapped_column(Text)
    policy_fingerprint: Mapped[str | None] = mapped_column(Text)

    @property
    def source_account_value_usd(self) -> Decimal | None:
        return self.source_perp_equity_usd

    @source_account_value_usd.setter
    def source_account_value_usd(self, value: Decimal | None) -> None:
        self.source_perp_equity_usd = value


class AuditLog(Base, TimestampMixin):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_actor_created", "actor", "created_at"),
        Index("ix_audit_logs_action_created", "action", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class PaperQuarantine(Base, TimestampMixin):
    __tablename__ = "paper_quarantine"
    account_key: Mapped[str] = mapped_column(Text, primary_key=True)
    relation: Mapped[str] = mapped_column(Text, primary_key=True)
    record_id: Mapped[str] = mapped_column(Text, primary_key=True)
    original: Mapped[dict[str, Any]] = mapped_column(JSONB)


class PaperCashEpoch(Base, TimestampMixin):
    __tablename__ = "paper_cash_epochs"
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("paper_trading_accounts.account_id"), primary_key=True
    )
    epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    cash_usd: Mapped[Decimal] = mapped_column(Numeric, server_default=text("0"))


class PaperCashEvent(Base, TimestampMixin):
    __tablename__ = "paper_cash_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_id", "epoch"], ["paper_cash_epochs.account_id", "paper_cash_epochs.epoch"]
        ),
    )
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_key: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric)
    reason: Mapped[str | None] = mapped_column(Text)


class PaperFillChange(Base):
    __tablename__ = "paper_fill_changes"
    __table_args__ = (Index("ix_paper_change_revision", "source_wallet", "revision"),)
    fill_id: Mapped[UUID] = mapped_column(
        ForeignKey("wallet_fills.id", ondelete="CASCADE"), primary_key=True
    )
    source_wallet: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(
        BigInteger, server_default=text("nextval('paper_fill_changes_revision_seq')")
    )


class PaperRecoveryCursor(Base):
    __tablename__ = "paper_recovery_cursors"
    source_wallet: Mapped[str] = mapped_column(Text, primary_key=True)
    completed: Mapped[int] = mapped_column(BigInteger, server_default=text("-1"))
    window_start_ms: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    high_water: Mapped[int | None] = mapped_column(BigInteger)
    after_key: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    pending: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_progress_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    discovered: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    duplicates: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    stalled_passes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))


class ResearchTrial(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "research_trials"
    __table_args__ = (
        Index(
            "uq_one_running_trial",
            "status",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    status: Mapped[str] = mapped_column(Text)
    protocol: Mapped[dict[str, Any]] = mapped_column(JSONB)
    fingerprint: Mapped[str] = mapped_column(Text)
    progress: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class ResearchRecord(Base):
    __tablename__ = "research_records"

    trial_id: Mapped[UUID] = mapped_column(ForeignKey("research_trials.id"), primary_key=True)
    week: Mapped[int] = mapped_column(Integer, primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    fingerprint: Mapped[str] = mapped_column(Text)
