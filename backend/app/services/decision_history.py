"""Opt-in observations of scoring and selection. Never choose wallets here."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    PaperTradingAccount,
    ScoreRun,
    ScoreRunMember,
    SelectionFrame,
    SourceTradeSyncState,
    TradingAccount,
    WalletEquityMetric,
    WalletScore,
    WatchedWallet,
)
from app.services.copy_policy import (
    COPY_ENGINE_VERSION,
    copy_policy_fingerprint,
    copy_policy_settings,
)
from app.services.copy_types import CopySourceAllocation
from app.services.hyperliquid_account_mode import source_mode_blocks_copying
from app.services.market_fees import MarketFeeTerms
from app.services.paper_experiments import account_experiment_rules

if TYPE_CHECKING:
    from app.services.source_trade_reconstruction_service import ReconstructedWalletTrades
    from app.services.wallet_score_service import WalletScoreMetrics


def serial(value: Any) -> str:
    if isinstance(value, Decimal | UUID):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"Unknown history value {type(value)}")


def canonical(value: Any) -> str:
    return json.dumps(value, default=serial, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def admission_reason(
    wallet: Mapping[str, Any], score: Mapping[str, Any] | None, settings: Settings
) -> str:
    if wallet.get("archived_at"):
        return "archived"
    if not wallet.get("enabled"):
        return "disabled"
    if wallet["polling_tier"] == "cooldown":
        return "cooldown"
    if not score:
        return "unscored"
    if score["score"] <= 0:
        return "nonpositive_score"
    if settings.scoring_current_drawdown_enabled:
        if score["current_drawdown_status"] != "ok":
            return "drawdown_unavailable"
        if source_mode_blocks_copying(wallet.get("user_abstraction")):
            return "account_mode_unsupported"
    if score["score"] < settings.trading_copy_min_source_score:
        return "below_threshold"
    return "eligible"


def holding_evidence(trades: ReconstructedWalletTrades, cutoff_ms: int) -> dict[str, Any]:
    """Freeze only reconstructed closes already loaded for this scoring pass."""
    closed = timed = rapid = 0
    profit = rapid_profit = Decimal(0)
    for item in trades.items:
        if item.status != "closed" or item.closed_at_ms is None or item.closed_at_ms >= cutoff_ms:
            continue
        closed += 1
        duration = item.duration_ms
        if duration is None or duration < 0 or duration != item.closed_at_ms - item.opened_at_ms:
            continue
        timed += 1
        gain = max(Decimal(0), item.net_pnl_usd)
        profit += gain
        if duration <= 10000:
            rapid += 1
            rapid_profit += gain
    return {
        "closed": closed,
        "timed": timed,
        "within10s": rapid,
        "positive": profit,
        "positiveWithin10s": rapid_profit,
    }


async def append_score_run(
    session: AsyncSession,
    *,
    settings: Settings,
    operation_id: str,
    cutoff: datetime,
    metrics: Sequence[WalletScoreMetrics],
    scores: list[dict[str, Any]],
    fee_terms: dict[str, MarketFeeTerms],
    holdings: dict[str, dict[str, Any]],
    include_disabled: bool,
) -> UUID:
    run_id = uuid4()
    features = {metric.wallet_address: metric for metric in metrics}
    by_address = {record["wallet_address"]: record for record in scores}
    result = await session.execute(
        select(
            WatchedWallet.address,
            WatchedWallet.enabled,
            WatchedWallet.polling_tier,
            WatchedWallet.archived_at,
            WatchedWallet.last_polled_at,
            WatchedWallet.last_seen_fill_at,
            WatchedWallet.fill_revision,
            WatchedWallet.copy_eligibility_started_at,
            WatchedWallet.user_abstraction,
            WatchedWallet.user_abstraction_checked_at,
            SourceTradeSyncState.synced_at,
            SourceTradeSyncState.fill_revision.label("synced_revision"),
            SourceTradeSyncState.unmatched_close_fill_count,
            SourceTradeSyncState.preexisting_open_fill_count,
            WalletEquityMetric.fetched_at.label("equity_fetched_at"),
        )
        .outerjoin(
            SourceTradeSyncState, SourceTradeSyncState.wallet_address == WatchedWallet.address
        )
        .outerjoin(WalletEquityMetric, WalletEquityMetric.wallet_address == WatchedWallet.address)
        .where(WatchedWallet.archived_at.is_(None) | WatchedWallet.address.in_(list(features)))
    )
    wallets = {row["address"]: dict(row) for row in result.mappings()}
    ranks = {
        address: i
        for i, address in enumerate(
            sorted(
                (
                    a
                    for a, r in by_address.items()
                    if r["score"] > 0
                    and wallets.get(a, {}).get("enabled")
                    and wallets[a]["polling_tier"] != "cooldown"
                ),
                key=lambda a: (-by_address[a]["score"], a),
            ),
            1,
        )
    }
    records = []
    for address in sorted(wallets.keys() | features.keys()):
        wallet = wallets.get(address)
        score = by_address.get(address)
        admission = admission_reason(wallet, score, settings) if wallet else "removed_during_run"
        records.append(
            dict(
                run_id=run_id,
                wallet_address=address,
                score=score["score"] if score else None,
                pool_rank=ranks.get(address),
                admission=admission,
                inputs=json.loads(
                    canonical(
                        {
                            "wallet": wallet,
                            "features": asdict(features[address]) if address in features else None,
                            "breakdown": score,
                            "holding": holdings.get(address),
                        }
                    )
                ),
            )
        )
    inputs = {
        "network": settings.hyperliquid_network,
        "engine": COPY_ENGINE_VERSION,
        "version": settings.app_version,
        "scoreIntervalSeconds": settings.scoring_round_interval_seconds,
        "memberCount": len(records),
        "windowDays": settings.scoring_window_days,
        "slots": settings.trading_copy_top_wallet_count,
        "settings": copy_policy_settings(settings),
        "includeDisabled": include_disabled,
        "fees": {coin: asdict(term) for coin, term in fee_terms.items()},
    }
    await session.execute(
        insert(ScoreRun).values(
            id=run_id,
            operation_id=operation_id,
            cutoff_at=cutoff,
            completed_at=datetime.now(UTC),
            policy=copy_policy_fingerprint(settings),
            inputs=json.loads(canonical(inputs)),
        )
    )
    for offset in range(0, len(records), 250):
        await session.execute(insert(ScoreRunMember), records[offset : offset + 250])
    return run_id


async def append_selection(
    session: AsyncSession,
    *,
    settings: Settings,
    effective_at: datetime,
    candidates: list[dict[str, Any]],
    allocations: Sequence[CopySourceAllocation],
    accounts: Sequence[PaperTradingAccount],
    monitored: Sequence[str] | set[str] | frozenset[str],
) -> None:
    slots = await session.execute(
        select(WatchedWallet.address, WatchedWallet.copy_eligibility_started_at).where(
            WatchedWallet.copy_eligibility_started_at.is_not(None)
        )
    )
    epochs = {address: started for address, started in slots}
    live = await session.execute(
        select(TradingAccount.key, TradingAccount.status, TradingAccount.lifecycle_version)
        .where(TradingAccount.account_type == "live")
        .order_by(TradingAccount.key)
    )
    selected = {a.source_wallet: a for a in allocations}
    eligible = {}
    for rank, row in enumerate(candidates, 1):
        address = row["address"]
        allocation = selected.get(address)
        reason = "outside_selection"
        if allocation and allocation.active:
            reason = (
                "retained"
                if row["copied"] and rank <= settings.trading_copy_source_retain_rank
                else "admitted"
            )
        elif allocation:
            reason = allocation.status_reason
        elif row["copied"]:
            reason = "dropped"
        eligible[address] = {
            "slotReason": reason,
            "eligibleRank": rank,
            "poolRank": row["pool_rank"],
            "score": row["score"],
            "run": row["history_run_id"],
        }
    sources = {
        a.source_wallet: {
            "active": a.active,
            "slot": a.has_realtime_slot,
            "monitored": a.source_wallet in monitored,
            "reason": a.status_reason,
            "allocation": a.allocation_pct,
            "started": epochs.get(a.source_wallet),
        }
        for a in allocations
    }
    paper = {
        a.key: {
            "id": a.account_id,
            "epoch": a.balance_epoch,
            "started": a.copy_started_at,
            "enabled": a.enabled,
            "exitOnly": a.exit_only_at,
            "initial": a.starting_balance_usd,
            "experiment": a.experiment_rules,
            "policy": copy_policy_fingerprint(settings, account_experiment_rules(a)),
        }
        for a in accounts
    }
    previous = await session.scalar(
        select(SelectionFrame).order_by(SelectionFrame.id.desc()).limit(1)
    )
    prior = previous.state["sources"] if previous else {}
    dropped = {w for w, row in prior.items() if row["active"] and w not in eligible}
    exits = {}
    if dropped:
        removed = await session.execute(
            select(
                WatchedWallet.address,
                WatchedWallet.enabled,
                WatchedWallet.archived_at,
                WatchedWallet.polling_tier,
                WatchedWallet.user_abstraction,
                WalletScore.score,
                WalletScore.current_drawdown_status,
            )
            .outerjoin(WalletScore, WalletScore.wallet_address == WatchedWallet.address)
            .where(WatchedWallet.address.in_(dropped))
        )
        for item in removed.mappings():
            exits[item["address"]] = admission_reason(
                dict(item), dict(item) if item["score"] is not None else None, settings
            )
        for address in dropped:
            exits.setdefault(address, "removed")
    state = {
        "endedSources": exits,
        "endedAccounts": sorted(set(previous.state["paper"]) - set(paper)) if previous else [],
        "eligible": eligible,
        "sources": sources,
        "paper": paper,
        "live": [dict(i) for i in live.mappings()],
        "policy": copy_policy_fingerprint(settings),
        "network": settings.hyperliquid_network,
        "engine": COPY_ENGINE_VERSION,
    }
    fingerprint = digest(state)
    if previous is None or previous.fingerprint != fingerprint:
        await session.execute(
            insert(SelectionFrame).values(
                effective_at=effective_at,
                observed_at=datetime.now(UTC),
                fingerprint=fingerprint,
                state=json.loads(canonical(state)),
            )
        )
