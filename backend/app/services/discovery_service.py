from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models import (
    DiscoveryImportRun,
    DiscoverySubaccountCheck,
    DiscoveryWalletCandidate,
    WalletFill,
    WatchedWallet,
)
from app.integrations.hyperliquid_builder_fills_client import HyperliquidBuilderFillsClient
from app.integrations.hyperliquid_client import HyperliquidClient, HyperliquidRateLimitError
from app.integrations.hyperliquid_leaderboard_client import HyperliquidLeaderboardClient
from app.schemas.discovery import (
    DiscoveryBackfillItem,
    DiscoveryBackfillResponse,
    DiscoveryCandidateListResponse,
    DiscoveryImportResponse,
    DiscoveryImportRunListResponse,
    DiscoveryImportRunRead,
    DiscoveryPrefilterResponse,
    DiscoveryPromoteItem,
    DiscoveryPromoteResponse,
    DiscoverySourceListResponse,
    DiscoverySourceRead,
)
from app.schemas.fill import WalletFillImportRequest
from app.schemas.wallet import normalize_wallet_address, normalize_wallet_label
from app.services.fill_import_service import (
    FillImportStorageLimitError,
    import_address_fills,
    target_fills_for_pages,
)
from app.services.hyperliquid_builder_fills_source import (
    BuilderFillsScreen,
    read_builder_fills,
    screen_builder_users,
)
from app.services.hyperliquid_leaderboard_source import (
    LeaderboardScreen,
    MasterSubaccount,
    fetch_master_subaccounts,
    get_window,
    screen_leaderboard_rows,
    select_ranked_rows,
    string_or_none,
    subaccount_wallet_candidates,
)
from app.services.hyperliquid_leaderboard_source import (
    window_label as leaderboard_window_label,
)
from app.services.job_lock_service import job_lock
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
from app.services.source_trade_reconstruction_service import (
    ReconstructedWalletTrades,
    reconstruct_wallet_trades,
    wallet_trades_in_window,
)
from app.services.wallet_cleanup_service import delete_wallet_data_rows
from app.services.wallet_equity_service import (
    WalletEquityMetrics,
    fetch_wallet_equity_metrics,
    store_wallet_equity_metrics,
)
from app.services.wallet_ignore_service import load_ignored_wallet_addresses
from app.services.wallet_labels import MAX_WALLET_LABEL_LENGTH, unique_wallet_labels
from app.services.wallet_score_service import (
    cost_coverage_score_cap,
    measure_copy_fit,
    small_copy_score_cap,
)

HYPERLIQUID_LEADERBOARD_SOURCES = {
    "hyperliquid_leaderboard_day": "day",
    "hyperliquid_leaderboard_week": "week",
    "hyperliquid_leaderboard_month": "month",
    "hyperliquid_leaderboard_all_time": "allTime",
}
# Every leaderboard row that passes a local screen, instead of the top rows by PnL.
HYPERLIQUID_SCREEN_SOURCE = "hyperliquid_leaderboard_screen"
# Users of the wallet apps whose routed fills Hyperliquid publishes each day.
HYPERLIQUID_BUILDER_FILLS_SOURCE = "hyperliquid_builder_fills"
HYPERLIQUID_VAULT_SOURCES = {
    "hyperliquid_vault_leaders_week": "week",
    "hyperliquid_vault_leaders": "month",
}

HYPERDASH_URL_SETTINGS = {
    "hyperdash_copytrading": "discovery_hyperdash_copytrading_url",
    "hyperdash_cohorts": "discovery_hyperdash_cohorts_url",
    "hyperdash_cohorts_very_profitable": "discovery_hyperdash_very_profitable_url",
    "hyperdash_cohorts_extremely_profitable": ("discovery_hyperdash_extremely_profitable_url"),
    "hyperdash_tagged": "discovery_hyperdash_tagged_url",
}
HYPERDASH_PNL_COHORT_SOURCES = {
    "hyperdash_cohorts",
    "hyperdash_cohorts_very_profitable",
    "hyperdash_cohorts_extremely_profitable",
}
HYPERTRACKER_SEGMENT_SOURCES = {
    "hypertracker_money_printer": 8,
    "hypertracker_smart_money": 9,
    "hypertracker_grinder": 10,
    "hypertracker_humble_earner": 11,
}
HYPERTRACKER_SEGMENT_SLUGS = {
    "hypertracker_money_printer": "money-printer",
    "hypertracker_smart_money": "smart-money",
    "hypertracker_grinder": "grinder",
    "hypertracker_humble_earner": "humble-earner",
}
HYPERTRACKER_SEGMENT_COHORTS = {
    "hypertracker_money_printer": "Money Printer",
    "hypertracker_smart_money": "Smart Money",
    "hypertracker_grinder": "Grinder",
    "hypertracker_humble_earner": "Humble Earner",
}
HYPERTRACKER_LEADERBOARD_SOURCES = {
    "hypertracker_avg_daily_perp_pnl": {
        "file": "avg_daily_perp_pnl_leaderboard.json",
        "slug": "avg-daily-perp-pnl",
        "cohort": "Avg Daily Perp PnL",
    },
}

HYPERDASH_GRAPHQL_URL = "https://api.hyperdash.com/graphql"
HYPERDASH_SYSTEM_GROUP_IDS = {
    "hyperdash_copytrading": "copytraders",
    "hyperdash_tagged": "tagged",
}
HYPERDASH_DEFAULT_COHORT_ID = "profitable"
HYPERDASH_GRAPHQL_PAGE_SIZE = 100
HYPERDASH_DEFAULT_COHORT_SORT = {"field": "copyScore", "order": "desc"}

HYPERDASH_SYSTEM_GROUP_QUERY = """
query GetSystemGroupTraders($groupId: ID!) {
  getSystemGroupTraders(groupId: $groupId) {
    address
    label
    displayName
    avatar
    twitter
    lastTradeAt
    lastFillAt
    pnl
    perpsEquity
    winrate
    pnlCohort
    sizeCohort
    totalTrades
    totalLongTrades
    totalShortTrades
    totalWinningTrades
    totalLosingTrades
    sharpe
    drawdown
    copyScore
    tag
    topAssets {
      coin
      volume
      pnl
    }
  }
}
"""

HYPERDASH_PNL_COHORT_QUERY = """
query GetPnlCohort($id: String!, $limit: Int!, $offset: Int!, $sortBy: CohortTraderSortInput) {
  analytics {
    pnlCohort(id: $id) {
      cohortInfo {
        id
        label
        range
        emoji
      }
      totalTraders
      totalAccountValue
      longNotional
      shortNotional
      profitTraders
      lossTraders
      topTraders(limit: $limit, offset: $offset, sortBy: $sortBy) {
        totalCount
        hasMore
        traders {
          address
          accountValue
          perpPnl
          copyScore
          displayName
          tag
          label
          verified
          totalNotional
          longNotional
          shortNotional
          lastTradeAt
          positions {
            coin
            size
            notionalSize
            unrealizedPnl
            entryPrice
          }
        }
      }
    }
  }
}
"""

SOURCE_LABELS = {
    "hyperliquid_leaderboard_day": "Hyperliquid 1D leaderboard",
    "hyperliquid_leaderboard_week": "Hyperliquid 7D leaderboard",
    "hyperliquid_leaderboard_month": "Hyperliquid 30D leaderboard",
    "hyperliquid_leaderboard_all_time": "Hyperliquid all-time leaderboard",
    HYPERLIQUID_SCREEN_SOURCE: "Hyperliquid leaderboard screen",
    HYPERLIQUID_BUILDER_FILLS_SOURCE: "Hyperliquid wallet apps",
    "hyperliquid_vault_leaders_week": "Hyperliquid 7D vault leaders",
    "hyperliquid_vault_leaders": "Hyperliquid 30D vault leaders",
    "hyperdash_copytrading": "Hyperdash copytrading",
    "hyperdash_cohorts": "Hyperdash profitable cohort",
    "hyperdash_cohorts_very_profitable": "Hyperdash very profitable cohort",
    "hyperdash_cohorts_extremely_profitable": "Hyperdash extremely profitable cohort",
    "hyperdash_tagged": "Hyperdash tagged traders",
    "hypertracker_money_printer": "HyperTracker Money Printer",
    "hypertracker_smart_money": "HyperTracker Smart Money",
    "hypertracker_grinder": "HyperTracker Grinder",
    "hypertracker_humble_earner": "HyperTracker Humble Earner",
    "hypertracker_avg_daily_perp_pnl": "HyperTracker avg daily perp PnL",
}

KNOWN_DISCOVERY_SOURCES = tuple(SOURCE_LABELS.keys())


class DiscoverySourceUnavailableError(RuntimeError):
    pass


class UnknownDiscoverySourceError(ValueError):
    pass


@dataclass(frozen=True)
class DiscoveryCandidate:
    wallet_address: str
    source: str
    source_rank: int | None = None
    source_label: str | None = None
    source_cohort: str | None = None
    account_value: Decimal | None = None
    source_pnl: Decimal | None = None
    source_roi: Decimal | None = None
    source_copy_score: Decimal | None = None
    account_role: str = "unknown"
    parent_address: str | None = None
    subaccount_name: str | None = None
    raw_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class DiscoverySourceResult:
    fetched: int
    skipped: int
    skip_reasons: dict[str, int]
    candidates: list[DiscoveryCandidate]
    metadata: dict[str, Any]
    # Set by a source that returns every match: caps the new candidates of one run.
    max_new: int | None = None


@dataclass(frozen=True)
class DiscoveryUpsertResult:
    inserted: int
    updated: int
    skipped: int
    skip_reasons: dict[str, int]
    # Rejected candidates evaluated again because their retry interval passed.
    retried: int = 0


@dataclass(frozen=True)
class PrefilterDecision:
    status: str
    fail_reason: str | None = None


@dataclass(frozen=True)
class CandidateTradeMetrics:
    fill_count: int
    closed_trade_count: int
    open_trade_count: int
    ignored_fill_count: int
    net_pnl_usd: Decimal
    profit_factor: Decimal | None
    win_rate: Decimal | None
    max_drawdown_pct: Decimal | None
    average_trade_notional_usd: Decimal
    last_trade_time_ms: int | None
    # None until measured, or when the wallet has no readable equity or copy cost.
    copy_size_ratio: Decimal | None = None
    cost_coverage_ratio: Decimal | None = None


@dataclass(frozen=True)
class SubaccountLookup:
    subaccounts: list[MasterSubaccount]
    checked_at: datetime


class DiscoveryFetchContext:
    """Upstream data shared by the sources of one discovery run.

    The leaderboard windows read one leaderboard and share most of their wallets,
    and both vault sources read one vault list, so each payload and each master's
    subaccount lookup is fetched at most once per run. Masters an earlier run
    checked within the recheck interval are not looked up at all.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        recently_checked_masters: frozenset[str] = frozenset(),
    ) -> None:
        self.settings = settings
        self.recently_checked_masters = recently_checked_masters
        self.subaccount_lookups = 0
        self.subaccount_lookups_skipped = 0
        self._client: HyperliquidClient | None = None
        self._leaderboard_rows: list[Any] | None = None
        self._vault_rows: list[Any] | None = None
        self._subaccounts_by_master: dict[str, SubaccountLookup] = {}
        self._pending_subaccount_checks: dict[str, SubaccountLookup] = {}

    async def __aenter__(self) -> DiscoveryFetchContext:
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def leaderboard_rows(self) -> list[Any]:
        if self._leaderboard_rows is None:
            payload = await HyperliquidLeaderboardClient(self.settings).get_leaderboard()
            rows = payload.get("leaderboardRows")
            self._leaderboard_rows = rows if isinstance(rows, list) else []
        return self._leaderboard_rows

    async def vault_rows(self) -> list[Any]:
        if self._vault_rows is None:
            self._vault_rows = await fetch_hyperliquid_vault_rows(self.settings)
        return self._vault_rows

    async def master_subaccounts(self, master_address: str) -> list[MasterSubaccount]:
        max_subaccounts = self.settings.discovery_import_max_subaccounts_per_wallet
        if max_subaccounts <= 0:
            return []
        if master_address in self.recently_checked_masters:
            self.subaccount_lookups_skipped += 1
            return []
        lookup = self._subaccounts_by_master.get(master_address)
        if lookup is None:
            if self._client is None:
                self._client = HyperliquidClient(self.settings).open()
            self.subaccount_lookups += 1
            subaccounts = await fetch_master_subaccounts(
                client=self._client,
                master_address=master_address,
                max_subaccounts=max_subaccounts,
            )
            if subaccounts is None:
                # A failed lookup is retried by the next source that lists the master.
                return []
            lookup = SubaccountLookup(subaccounts=subaccounts, checked_at=datetime.now(UTC))
            self._subaccounts_by_master[master_address] = lookup
        else:
            self.subaccount_lookups_skipped += 1
        self._pending_subaccount_checks[master_address] = lookup
        return lookup.subaccounts

    def take_pending_subaccount_checks(self) -> dict[str, SubaccountLookup]:
        """Checks whose subaccount candidates the current source returned."""

        pending = self._pending_subaccount_checks
        self._pending_subaccount_checks = {}
        return pending

    def discard_pending_subaccount_checks(self) -> None:
        self._pending_subaccount_checks = {}


async def load_recently_checked_subaccount_masters(
    session: AsyncSession,
    *,
    settings: Settings,
) -> frozenset[str]:
    recheck_hours = settings.discovery_import_subaccounts_recheck_hours
    if not settings.discovery_import_subaccounts_enabled or recheck_hours <= 0:
        return frozenset()
    cutoff = datetime.now(UTC) - timedelta(hours=recheck_hours)
    result = await session.execute(
        select(DiscoverySubaccountCheck.master_address).where(
            DiscoverySubaccountCheck.checked_at >= cutoff
        )
    )
    return frozenset(result.scalars().all())


async def store_subaccount_checks(
    session: AsyncSession,
    checks: dict[str, SubaccountLookup],
) -> None:
    if not checks:
        return
    stmt = insert(DiscoverySubaccountCheck).values(
        [
            {
                "master_address": master_address,
                "subaccount_count": len(lookup.subaccounts),
                "checked_at": lookup.checked_at,
            }
            for master_address, lookup in checks.items()
        ]
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["master_address"],
            set_={
                "subaccount_count": stmt.excluded.subaccount_count,
                "checked_at": stmt.excluded.checked_at,
            },
        )
    )


# Upper bound for evaluating candidates earlier runs imported but never prefiltered.
DISCOVERY_LEFTOVER_PREFILTER_LIMIT = 5000
# A check takes minutes at most, so one that has run this long was cut off by a
# restart or a cancellation.
INTERRUPTED_BACKFILL_AFTER = timedelta(hours=1)

# A candidate rejected on its equity curve before any fill was fetched.
EMPTY_CANDIDATE_TRADE_METRICS = CandidateTradeMetrics(
    fill_count=0,
    closed_trade_count=0,
    open_trade_count=0,
    ignored_fill_count=0,
    net_pnl_usd=Decimal("0"),
    profit_factor=None,
    win_rate=None,
    max_drawdown_pct=None,
    average_trade_notional_usd=Decimal("0"),
    last_trade_time_ms=None,
)


async def list_discovery_sources(
    *,
    settings: Settings | None = None,
) -> DiscoverySourceListResponse:
    resolved_settings = settings or get_settings()
    default_sources = set(resolved_settings.discovery_default_sources)
    items: list[DiscoverySourceRead] = []

    for source in KNOWN_DISCOVERY_SOURCES:
        if (
            source in HYPERLIQUID_LEADERBOARD_SOURCES
            or source in HYPERLIQUID_VAULT_SOURCES
            or source in {HYPERLIQUID_SCREEN_SOURCE, HYPERLIQUID_BUILDER_FILLS_SOURCE}
        ):
            provider = "hyperliquid"
        elif source in HYPERDASH_URL_SETTINGS:
            provider = "hyperdash"
        else:
            provider = "hypertracker"
        if source == HYPERLIQUID_BUILDER_FILLS_SOURCE:
            configured = bool(resolved_settings.discovery_hyperliquid_builder_fills_builders)
        elif provider == "hyperliquid":
            configured = True
        elif provider == "hyperdash":
            configured = bool(hyperdash_url_for_source(source, resolved_settings))
        else:
            configured = bool(hypertracker_static_base_url(resolved_settings))
        notes = None
        if source == HYPERLIQUID_BUILDER_FILLS_SOURCE and not configured:
            notes = "Set discovery_hyperliquid_builder_fills_builders before running this source."
        if source in HYPERDASH_URL_SETTINGS and not configured:
            notes = "Set the matching discovery_hyperdash_*_url config before running this source."
        if (
            source in HYPERTRACKER_SEGMENT_SOURCES or source in HYPERTRACKER_LEADERBOARD_SOURCES
        ) and not configured:
            notes = "Set discovery_hypertracker_static_base_url before running this source."
        items.append(
            DiscoverySourceRead(
                key=source,
                label=SOURCE_LABELS[source],
                provider=provider,
                enabled=resolved_settings.discovery_enabled and source in default_sources,
                configured=configured,
                notes=notes,
            )
        )

    return DiscoverySourceListResponse(items=items)


async def run_discovery_import(
    session: AsyncSession,
    *,
    sources: list[str] | None = None,
    limit: int | None = None,
    run_pipeline: bool = True,
    settings: Settings | None = None,
    use_lock: bool = True,
    operation_run_id: str | None = None,
) -> DiscoveryImportResponse:
    """Import the named sources, or the default sources that are due without any.

    An empty list reads no source and only finishes what earlier imports left behind.
    """

    if use_lock:
        async with job_lock(session, key="discovery_import", ttl_seconds=12 * 60 * 60):
            return await run_discovery_import(
                session,
                sources=sources,
                limit=limit,
                run_pipeline=run_pipeline,
                settings=settings,
                use_lock=False,
                operation_run_id=operation_run_id,
            )

    resolved_settings = settings or get_settings()
    resolved_run_id = operation_run_id or new_operation_run_id()
    if sources is None:
        requested_sources = await load_due_sources(
            session,
            sources=normalize_requested_sources(resolved_settings.discovery_default_sources),
            settings=resolved_settings,
        )
    else:
        requested_sources = normalize_requested_sources(sources) if sources else []
    requested_limit = limit or resolved_settings.discovery_import_limit
    payload = discovery_operation_payload(
        sources=requested_sources,
        limit=requested_limit,
        run_pipeline=run_pipeline,
        stage="starting",
        stage_label="Starting discovery",
        stage_detail="Preparing discovery sources.",
        progress_percent=0,
        progress_current=0,
        progress_total=100,
    )
    payload["runId"] = resolved_run_id

    await mark_operation_started(session, key="discovery_import", payload=payload)
    try:
        await raise_if_operation_cancellation_requested(
            session,
            key="discovery_import",
            run_id=resolved_run_id,
        )
        response = await _run_discovery_import(
            session,
            sources=requested_sources,
            limit=limit,
            run_pipeline=run_pipeline,
            operation_payload=payload,
            settings=resolved_settings,
            operation_run_id=resolved_run_id,
        )
        await raise_if_operation_cancellation_requested(
            session,
            key="discovery_import",
            run_id=resolved_run_id,
        )
    except OperationCanceledError:
        await session.rollback()
        await mark_operation_canceled(
            session,
            key="discovery_import",
            run_id=resolved_run_id,
        )
        raise
    except Exception as exc:
        await session.rollback()
        await mark_operation_failed(
            session,
            key="discovery_import",
            error=str(exc) or exc.__class__.__name__,
            payload=payload,
        )
        raise

    await mark_operation_succeeded(
        session,
        key="discovery_import",
        payload={
            **payload,
            "stage": "complete",
            "stageLabel": "Discovery complete",
            "stageDetail": "Discovery import, prefilter, backfill and pool insert checks finished.",
            "progressPercent": 100,
            "progressCurrent": 100,
            "progressTotal": 100,
            "fetched": response.fetched,
            "candidates": response.candidate_count,
            "inserted": response.inserted,
            "updated": response.updated,
            "skipped": response.skipped,
            "skipReasons": response.skip_reasons,
            "failedSources": response.failed_sources,
            "prefilterAccepted": response.prefilter.accepted if response.prefilter else 0,
            "prefilterRejected": response.prefilter.rejected if response.prefilter else 0,
            "backfilled": response.backfill.backfilled if response.backfill else 0,
            "poolInserted": response.backfill.pool_inserted if response.backfill else 0,
            "poolDuplicate": response.backfill.pool_duplicate if response.backfill else 0,
            "backfillFailed": response.backfill.failed if response.backfill else 0,
        },
    )
    return response


async def run_discovery_prefilter(
    session: AsyncSession,
    *,
    source: str | None = None,
    status: str | None = None,
    limit: int = 500,
    settings: Settings | None = None,
    use_lock: bool = True,
) -> DiscoveryPrefilterResponse:
    if use_lock:
        async with job_lock(session, key="discovery_prefilter", ttl_seconds=2 * 60 * 60):
            return await run_discovery_prefilter(
                session,
                source=source,
                status=status,
                limit=limit,
                settings=settings,
                use_lock=False,
            )

    resolved_settings = settings or get_settings()
    payload = {"source": source, "status": status, "limit": limit}
    await mark_operation_started(session, key="discovery_prefilter", payload=payload)
    try:
        response = await prefilter_discovery_candidates(
            session,
            source=source,
            status=status,
            limit=limit,
            settings=resolved_settings,
            commit=True,
        )
    except Exception as exc:
        await session.rollback()
        await mark_operation_failed(
            session,
            key="discovery_prefilter",
            error=str(exc) or exc.__class__.__name__,
            payload=payload,
        )
        raise

    await mark_operation_succeeded(
        session,
        key="discovery_prefilter",
        payload={
            **payload,
            "evaluated": response.evaluated,
            "accepted": response.accepted,
            "rejected": response.rejected,
            "unchanged": response.unchanged,
        },
    )
    return response


async def run_discovery_candidate_backfill(
    session: AsyncSession,
    *,
    source: str | None = None,
    limit: int | None = None,
    retry_failed: bool = False,
    settings: Settings | None = None,
    use_lock: bool = True,
) -> DiscoveryBackfillResponse:
    if use_lock:
        async with job_lock(session, key="discovery_backfill", ttl_seconds=12 * 60 * 60):
            return await run_discovery_candidate_backfill(
                session,
                source=source,
                limit=limit,
                retry_failed=retry_failed,
                settings=settings,
                use_lock=False,
            )

    resolved_settings = settings or get_settings()
    batch_limit = limit or resolved_settings.discovery_candidate_backfill_batch_size
    payload = {
        "source": source,
        "limit": batch_limit,
        "days": resolved_settings.discovery_candidate_backfill_days,
        "targetFills": resolved_settings.discovery_candidate_backfill_target_fills,
        "retryFailed": retry_failed,
    }
    await mark_operation_started(session, key="discovery_backfill", payload=payload)
    try:
        response = await backfill_discovery_candidates(
            session,
            source=source,
            run_ids=None,
            limit=batch_limit,
            retry_failed=retry_failed,
            settings=resolved_settings,
        )
    except Exception as exc:
        await session.rollback()
        await mark_operation_failed(
            session,
            key="discovery_backfill",
            error=str(exc) or exc.__class__.__name__,
            payload=payload,
        )
        raise

    await mark_operation_succeeded(
        session,
        key="discovery_backfill",
        payload={
            **payload,
            "scanned": response.scanned,
            "backfilled": response.backfilled,
            "accepted": response.accepted,
            "rejected": response.rejected,
            "promoted": response.promoted,
            "poolInserted": response.pool_inserted,
            "poolDuplicate": response.pool_duplicate,
            "failed": response.failed,
            "skipped": response.skipped,
        },
    )
    return response


async def run_discovery_candidate_promotion(
    session: AsyncSession,
    *,
    source: str | None = None,
    limit: int | None = None,
    include_unbackfilled: bool = False,
    run_all: bool = False,
    max_batches: int = 1,
    settings: Settings | None = None,
    use_lock: bool = True,
) -> DiscoveryPromoteResponse:
    if use_lock:
        async with job_lock(session, key="discovery_promotion", ttl_seconds=2 * 60 * 60):
            return await run_discovery_candidate_promotion(
                session,
                source=source,
                limit=limit,
                include_unbackfilled=include_unbackfilled,
                run_all=run_all,
                max_batches=max_batches,
                settings=settings,
                use_lock=False,
            )

    resolved_settings = settings or get_settings()
    batch_limit = limit or resolved_settings.discovery_promotion_batch_size
    require_backfill = (
        resolved_settings.discovery_promotion_require_backfill and not include_unbackfilled
    )
    payload = {
        "source": source,
        "limit": batch_limit,
        "requireBackfill": require_backfill,
        "runAll": run_all,
        "maxBatches": max_batches,
    }
    await mark_operation_started(session, key="discovery_promotion", payload=payload)
    try:
        if run_all:
            response = await promote_all_discovery_candidates(
                session,
                source=source,
                limit=batch_limit,
                require_backfill=require_backfill,
                max_batches=max_batches,
                settings=resolved_settings,
            )
        else:
            response = await promote_discovery_candidates(
                session,
                source=source,
                limit=batch_limit,
                require_backfill=require_backfill,
                settings=resolved_settings,
            )
    except Exception as exc:
        await session.rollback()
        await mark_operation_failed(
            session,
            key="discovery_promotion",
            error=str(exc) or exc.__class__.__name__,
            payload=payload,
        )
        raise

    await mark_operation_succeeded(
        session,
        key="discovery_promotion",
        payload={
            **payload,
            "scanned": response.scanned,
            "promoted": response.promoted,
            "inserted": response.inserted,
            "duplicate": response.duplicate,
            "skipped": response.skipped,
        },
    )
    return response


async def load_due_sources(
    session: AsyncSession,
    *,
    sources: list[str],
    settings: Settings,
) -> list[str]:
    """The sources without a successful run within their own least interval.

    Only for a run that names no sources: one that does always reads them.
    """

    now = datetime.now(UTC)
    intervals = settings.discovery_import_source_min_interval_hours
    limited = [source for source in sources if intervals.get(source, 0) > 0]
    if not limited:
        return sources
    result = await session.execute(
        select(DiscoveryImportRun.source, func.max(DiscoveryImportRun.started_at))
        .where(
            DiscoveryImportRun.source.in_(limited),
            DiscoveryImportRun.status == "succeeded",
        )
        .group_by(DiscoveryImportRun.source)
    )
    last_runs = {source: started_at for source, started_at in result.all()}
    return [
        source
        for source in sources
        if source not in last_runs
        or last_runs[source] <= now - timedelta(hours=intervals.get(source, 0))
    ]


@dataclass(frozen=True)
class DiscoveryStartPlan:
    """What a starting worker does before it returns to the regular import times."""

    sources: list[str]
    unfinished_candidates: int
    # When the next full import is due; None counts the interval from this start.
    next_import_at: datetime | None


async def load_discovery_start_plan(
    session: AsyncSession,
    *,
    settings: Settings,
) -> DiscoveryStartPlan:
    """Read only the default sources that no import has tried within the interval.

    A restart would otherwise read every source again, however recently it was read.
    """

    interval = timedelta(seconds=settings.discovery_import_interval_seconds)
    sources = normalize_requested_sources(settings.discovery_default_sources)
    result = await session.execute(
        select(DiscoveryImportRun.source, func.max(DiscoveryImportRun.started_at))
        .where(
            DiscoveryImportRun.source.in_(sources),
            DiscoveryImportRun.started_at > datetime.now(UTC) - interval,
        )
        .group_by(DiscoveryImportRun.source)
    )
    recent_runs = {source: started_at for source, started_at in result.all()}
    due_sources = await load_due_sources(session, sources=sources, settings=settings)
    unfinished = await session.scalar(
        select(func.count()).where(
            or_(
                DiscoveryWalletCandidate.status == "discovered",
                and_(DiscoveryWalletCandidate.status == "accepted", awaiting_backfill()),
            )
        )
    )
    return DiscoveryStartPlan(
        sources=[source for source in due_sources if source not in recent_runs],
        unfinished_candidates=int(unfinished or 0),
        next_import_at=min(recent_runs.values()) + interval if recent_runs else None,
    )


async def _run_discovery_import(
    session: AsyncSession,
    *,
    sources: list[str],
    limit: int | None,
    run_pipeline: bool,
    operation_payload: dict[str, Any],
    settings: Settings,
    operation_run_id: str,
) -> DiscoveryImportResponse:
    # Plain copies: the rollback after a failing source expires every loaded model.
    runs: list[DiscoveryImportRunRead] = []
    candidate_models: list[DiscoveryWalletCandidate] = []
    prefilter_response: DiscoveryPrefilterResponse | None = None
    backfill_response: DiscoveryBackfillResponse | None = None
    skip_reasons: dict[str, int] = {}

    source_count = max(1, len(sources))
    recently_checked_masters = await load_recently_checked_subaccount_masters(
        session,
        settings=settings,
    )
    async with DiscoveryFetchContext(
        settings,
        recently_checked_masters=recently_checked_masters,
    ) as fetch_context:
        for source_index, source in enumerate(sources, start=1):
            await raise_if_operation_cancellation_requested(
                session,
                key="discovery_import",
                run_id=operation_run_id,
            )
            await update_discovery_operation_progress(
                session,
                operation_payload,
                stage="source_import",
                stage_label="Importing candidates",
                stage_detail=f"Fetching source {source_index} of {source_count}: {source}.",
                progress_percent=progress_between(
                    start=0,
                    end=25,
                    current=source_index - 1,
                    total=source_count,
                ),
                extra={
                    "currentSource": source,
                    "sourceIndex": source_index,
                    "sourceCount": source_count,
                },
            )
            source_limit = discovery_source_limit(
                source,
                requested_limit=limit,
                settings=settings,
            )
            run = DiscoveryImportRun(
                id=uuid4(),
                source=source,
                status="running",
                requested_limit=source_limit,
            )
            session.add(run)
            await session.flush()

            try:
                source_result = await fetch_discovery_source(
                    source,
                    limit=source_limit,
                    settings=settings,
                    context=fetch_context,
                )
                await raise_if_operation_cancellation_requested(
                    session,
                    key="discovery_import",
                    run_id=operation_run_id,
                )
                upsert_result = await upsert_discovery_candidates(
                    session,
                    run_id=run.id,
                    candidates=source_result.candidates,
                    readmit_archived_after_days=(
                        settings.discovery_promotion_readmit_archived_after_days
                    ),
                    readmit_recheck_hours=settings.discovery_promotion_readmit_recheck_hours,
                    retry_rejected_after_days=(settings.discovery_import_retry_rejected_after_days),
                    max_new=source_result.max_new,
                )
                merge_counts(skip_reasons, source_result.skip_reasons)
                merge_counts(skip_reasons, upsert_result.skip_reasons)
                run.status = "succeeded"
                run.fetched_count = source_result.fetched
                run.candidate_count = upsert_result.inserted + upsert_result.updated
                run.inserted_count = upsert_result.inserted
                run.updated_count = upsert_result.updated
                run.skipped_count = source_result.skipped + upsert_result.skipped
                run.finished_at = datetime.now(UTC)
                run_skip_reasons: dict[str, int] = {}
                merge_counts(run_skip_reasons, source_result.skip_reasons)
                merge_counts(run_skip_reasons, upsert_result.skip_reasons)
                run.run_metadata = {
                    **source_result.metadata,
                    "skipReasons": run_skip_reasons,
                    "retriedRejected": upsert_result.retried,
                }
                await store_subaccount_checks(
                    session,
                    fetch_context.take_pending_subaccount_checks(),
                )
                await session.commit()
                runs.append(DiscoveryImportRunRead.model_validate(run))
                await update_discovery_operation_progress(
                    session,
                    operation_payload,
                    stage="source_import",
                    stage_label="Importing candidates",
                    stage_detail=(
                        f"Imported {source}: {upsert_result.inserted} new, "
                        f"{upsert_result.skipped} skipped."
                    ),
                    progress_percent=progress_between(
                        start=0,
                        end=25,
                        current=source_index,
                        total=source_count,
                    ),
                    extra=discovery_run_progress_counts(runs)
                    | {"skipReasons": skip_reasons}
                    | {
                        "currentSource": source,
                        "sourceIndex": source_index,
                        "sourceCount": source_count,
                    },
                )
            except OperationCanceledError:
                await session.rollback()
                raise
            except Exception as exc:
                error_message = str(exc) or exc.__class__.__name__
                await session.rollback()
                fetch_context.discard_pending_subaccount_checks()
                failed_run = DiscoveryImportRun(
                    id=run.id,
                    source=source,
                    status="failed",
                    requested_limit=source_limit,
                    error=error_message,
                    finished_at=datetime.now(UTC),
                    run_metadata={"source": source},
                )
                session.add(failed_run)
                await session.commit()
                runs.append(DiscoveryImportRunRead.model_validate(failed_run))
                await update_discovery_operation_progress(
                    session,
                    operation_payload,
                    stage="source_import",
                    stage_label="Importing candidates",
                    stage_detail=f"Source {source} failed: {error_message}.",
                    progress_percent=progress_between(
                        start=0,
                        end=25,
                        current=source_index,
                        total=source_count,
                    ),
                    extra=discovery_run_progress_counts(runs)
                    | {"skipReasons": skip_reasons}
                    | {
                        "currentSource": source,
                        "sourceIndex": source_index,
                        "sourceCount": source_count,
                    },
                )

    await raise_if_operation_cancellation_requested(
        session,
        key="discovery_import",
        run_id=operation_run_id,
    )
    run_ids = [run.id for run in runs if run.status == "succeeded"]
    if (
        run_pipeline
        and settings.discovery_prefilter_enabled
        and settings.discovery_prefilter_run_after_import
    ):
        candidate_count = sum(run.candidate_count for run in runs if run.status == "succeeded")
        await update_discovery_operation_progress(
            session,
            operation_payload,
            stage="prefilter",
            stage_label="Filtering candidates",
            stage_detail=f"Running source-quality filters on {candidate_count} new candidates.",
            progress_percent=25,
            extra=discovery_run_progress_counts(runs)
            | {"skipReasons": skip_reasons, "prefilterTotal": candidate_count},
        )
        prefilter_response = await prefilter_discovery_candidates(
            session,
            run_ids=run_ids,
            limit=max(1, candidate_count),
            settings=settings,
            commit=False,
        )
        # Candidates an interrupted earlier run imported but never evaluated are
        # skipped by every later import, so they are evaluated here.
        await prefilter_discovery_candidates(
            session,
            status="discovered",
            limit=DISCOVERY_LEFTOVER_PREFILTER_LIMIT,
            settings=settings,
            commit=False,
        )
        await session.flush()
        await update_discovery_operation_progress(
            session,
            operation_payload,
            stage="prefilter",
            stage_label="Filtering candidates",
            stage_detail=(
                f"Prefilter accepted {prefilter_response.accepted}, "
                f"rejected {prefilter_response.rejected}."
            ),
            progress_percent=35,
            extra=discovery_run_progress_counts(runs)
            | {"skipReasons": skip_reasons}
            | {
                "prefilterEvaluated": prefilter_response.evaluated,
                "prefilterAccepted": prefilter_response.accepted,
                "prefilterRejected": prefilter_response.rejected,
                "prefilterUnchanged": prefilter_response.unchanged,
            },
        )

        backfill_total = await count_unbackfilled_accepted_candidates(session)
        backfill_processed = 0

        async def on_backfill_progress(event: dict[str, Any]) -> None:
            nonlocal backfill_processed
            await raise_if_operation_cancellation_requested(
                session,
                key="discovery_import",
                run_id=operation_run_id,
            )
            if event.get("event") in {"candidate_finished", "candidate_failed"}:
                backfill_processed = min(backfill_total, backfill_processed + 1)
            current_wallet = str(event.get("walletAddress") or "")
            event_label = str(event.get("label") or "Backfilling accepted candidates")
            await update_discovery_operation_progress(
                session,
                operation_payload,
                stage="backfill",
                stage_label="Backfilling candidates",
                stage_detail=event_label,
                progress_percent=progress_between(
                    start=35,
                    end=95,
                    current=backfill_processed,
                    total=max(1, backfill_total),
                ),
                extra=discovery_run_progress_counts(runs)
                | {"skipReasons": skip_reasons}
                | {
                    "backfillProcessed": backfill_processed,
                    "backfillTotal": backfill_total,
                    "currentWallet": current_wallet or None,
                },
            )

        await update_discovery_operation_progress(
            session,
            operation_payload,
            stage="backfill",
            stage_label="Backfilling candidates",
            stage_detail=f"Backfilling {backfill_total} accepted candidates.",
            progress_percent=35,
            extra=discovery_run_progress_counts(runs)
            | {"skipReasons": skip_reasons}
            | {
                "backfillProcessed": 0,
                "backfillTotal": backfill_total,
            },
        )
        await raise_if_operation_cancellation_requested(
            session,
            key="discovery_import",
            run_id=operation_run_id,
        )
        # Every accepted candidate without fills, including those an interrupted
        # earlier run left behind, so a restart or rate-limit pause loses none.
        backfill_response = await backfill_all_discovery_candidates(
            session,
            run_ids=None,
            settings=settings,
            progress_callback=on_backfill_progress,
        )
        await update_discovery_operation_progress(
            session,
            operation_payload,
            stage="finalizing",
            stage_label="Finalizing discovery",
            stage_detail=(
                f"Backfilled {backfill_response.backfilled}, "
                f"added {backfill_response.pool_inserted} new wallets to pool."
            ),
            progress_percent=95,
            extra=discovery_run_progress_counts(runs)
            | {"skipReasons": skip_reasons}
            | {
                "backfilled": backfill_response.backfilled,
                "accepted": backfill_response.accepted,
                "rejected": backfill_response.rejected,
                "promoted": backfill_response.promoted,
                "poolInserted": backfill_response.pool_inserted,
                "poolDuplicate": backfill_response.pool_duplicate,
                "backfillFailed": backfill_response.failed,
            },
        )

    await raise_if_operation_cancellation_requested(
        session,
        key="discovery_import",
        run_id=operation_run_id,
    )
    await session.commit()

    if runs:
        run_ids = [run.id for run in runs]
        result = await session.execute(
            select(DiscoveryWalletCandidate)
            .where(DiscoveryWalletCandidate.last_import_run_id.in_(run_ids))
            .order_by(
                DiscoveryWalletCandidate.source.asc(),
                DiscoveryWalletCandidate.source_rank.asc().nulls_last(),
                DiscoveryWalletCandidate.last_seen_at.desc(),
            )
            .limit(250)
        )
        candidate_models = list(result.scalars().all())

    return DiscoveryImportResponse(
        requested_sources=sources,
        limit=limit if limit is not None else settings.discovery_import_limit,
        runs=runs,
        candidates=candidate_models,
        fetched=sum(run.fetched_count for run in runs),
        candidate_count=sum(run.candidate_count for run in runs),
        inserted=sum(run.inserted_count for run in runs),
        updated=sum(run.updated_count for run in runs),
        skipped=sum(run.skipped_count for run in runs),
        skip_reasons=skip_reasons,
        failed_sources=sum(1 for run in runs if run.status == "failed"),
        prefilter=prefilter_response,
        backfill=backfill_response,
    )


def discovery_operation_payload(
    *,
    sources: list[str],
    limit: int,
    run_pipeline: bool,
    stage: str,
    stage_label: str,
    stage_detail: str,
    progress_percent: int,
    progress_current: int,
    progress_total: int,
) -> dict[str, Any]:
    return {
        "sources": sources,
        "limit": limit,
        "runPipeline": run_pipeline,
        "stage": stage,
        "stageLabel": stage_label,
        "stageDetail": stage_detail,
        "progressPercent": clamp_progress(progress_percent),
        "progressCurrent": progress_current,
        "progressTotal": progress_total,
    }


async def update_discovery_operation_progress(
    session: AsyncSession,
    base_payload: dict[str, Any],
    *,
    stage: str,
    stage_label: str,
    stage_detail: str,
    progress_percent: int,
    extra: dict[str, Any] | None = None,
) -> None:
    payload = {
        **base_payload,
        **(extra or {}),
        "stage": stage,
        "stageLabel": stage_label,
        "stageDetail": stage_detail,
        "progressPercent": clamp_progress(progress_percent),
        "progressCurrent": clamp_progress(progress_percent),
        "progressTotal": 100,
    }
    await mark_operation_progress(session, key="discovery_import", payload=payload)


def discovery_run_progress_counts(runs: list[DiscoveryImportRunRead]) -> dict[str, int]:
    return {
        "fetched": sum(run.fetched_count for run in runs),
        "candidates": sum(run.candidate_count for run in runs),
        "inserted": sum(run.inserted_count for run in runs),
        "updated": sum(run.updated_count for run in runs),
        "skipped": sum(run.skipped_count for run in runs),
        "failedSources": sum(1 for run in runs if run.status == "failed"),
    }


def add_count(counts: dict[str, int], key: str, amount: int = 1) -> None:
    if amount <= 0:
        return
    counts[key] = counts.get(key, 0) + amount


def merge_counts(target: dict[str, int], source: dict[str, int]) -> None:
    for key, value in source.items():
        add_count(target, key, value)


def progress_between(*, start: int, end: int, current: int, total: int) -> int:
    if total <= 0:
        return clamp_progress(end)
    span = end - start
    return clamp_progress(round(start + (span * current / total)))


def clamp_progress(value: int | float) -> int:
    return max(0, min(100, int(round(value))))


def discovery_source_limit(
    source: str,
    *,
    requested_limit: int | None,
    settings: Settings,
) -> int:
    """The caller's limit, else the source's own limit, else the import default."""

    if requested_limit is not None:
        return requested_limit
    return settings.discovery_import_source_limits.get(source, settings.discovery_import_limit)


async def fetch_discovery_source(
    source: str,
    *,
    limit: int,
    settings: Settings,
    context: DiscoveryFetchContext | None = None,
) -> DiscoverySourceResult:
    if context is None:
        async with DiscoveryFetchContext(settings) as owned_context:
            return await fetch_discovery_source(
                source,
                limit=limit,
                settings=settings,
                context=owned_context,
            )
    if source in HYPERLIQUID_LEADERBOARD_SOURCES:
        return await fetch_hyperliquid_leaderboard_source(
            source,
            limit=limit,
            settings=settings,
            context=context,
        )
    if source == HYPERLIQUID_SCREEN_SOURCE:
        return await fetch_hyperliquid_leaderboard_screen_source(
            limit=limit,
            settings=settings,
            context=context,
        )
    if source == HYPERLIQUID_BUILDER_FILLS_SOURCE:
        return await fetch_hyperliquid_builder_fills_source(limit=limit, settings=settings)
    if source in HYPERLIQUID_VAULT_SOURCES:
        return await fetch_hyperliquid_vault_leaders_source(
            source,
            limit=limit,
            settings=settings,
            context=context,
        )
    if source in HYPERDASH_URL_SETTINGS:
        return await fetch_hyperdash_source(source, limit=limit, settings=settings)
    if source in HYPERTRACKER_SEGMENT_SOURCES:
        return await fetch_hypertracker_segment_source(source, limit=limit, settings=settings)
    if source in HYPERTRACKER_LEADERBOARD_SOURCES:
        return await fetch_hypertracker_leaderboard_source(source, limit=limit, settings=settings)
    raise UnknownDiscoverySourceError(f"Unknown discovery source: {source}")


async def fetch_hyperliquid_leaderboard_source(
    source: str,
    *,
    limit: int,
    settings: Settings,
    context: DiscoveryFetchContext,
) -> DiscoverySourceResult:
    window = HYPERLIQUID_LEADERBOARD_SOURCES[source]
    rows = await context.leaderboard_rows()

    selected_rows = select_ranked_rows(
        rows,
        limit=limit,
        window=window,
        sort_metric=settings.discovery_hyperliquid_sort_metric,
    )
    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}
    subaccount_lookups_before = context.subaccount_lookups
    subaccount_lookups_skipped_before = context.subaccount_lookups_skipped

    for rank, row in enumerate(selected_rows, start=1):
        if not isinstance(row, dict):
            skipped += 1
            add_count(skip_reasons, "invalid_source_row")
            continue
        raw_address = row.get("ethAddress")
        if not isinstance(raw_address, str):
            skipped += 1
            add_count(skip_reasons, "missing_address")
            continue
        try:
            address = normalize_wallet_address(raw_address)
        except ValueError:
            skipped += 1
            add_count(skip_reasons, "invalid_address")
            continue

        performance = get_window(row, window) or {}
        display_name = row.get("displayName") if isinstance(row.get("displayName"), str) else None
        account_value = decimal_or_none(row.get("accountValue"))
        candidates.append(
            DiscoveryCandidate(
                wallet_address=address,
                source=source,
                source_rank=rank,
                source_label=display_name or f"HL {leaderboard_window_label(window)} #{rank}",
                source_cohort=leaderboard_window_label(window),
                account_value=account_value,
                source_pnl=decimal_or_none(performance.get("pnl")),
                source_roi=decimal_or_none(performance.get("roi")),
                account_role="master",
                raw_payload=compact_leaderboard_payload(row, window=window),
            )
        )

        if settings.discovery_import_subaccounts_enabled:
            subaccounts = subaccount_wallet_candidates(
                await context.master_subaccounts(address),
                master_address=address,
                rank=rank,
                display_name=display_name,
                row=row,
                window=window,
            )
            for subaccount in subaccounts:
                candidates.append(
                    DiscoveryCandidate(
                        wallet_address=subaccount.address,
                        source=source,
                        source_rank=rank,
                        source_label=subaccount.label,
                        source_cohort=f"{leaderboard_window_label(window)} subaccount",
                        account_value=decimal_or_none(subaccount.account_value),
                        source_pnl=decimal_or_none(subaccount.window_pnl),
                        source_roi=decimal_or_none(subaccount.window_roi),
                        account_role="subaccount",
                        parent_address=subaccount.parent_address,
                        subaccount_name=subaccount.subaccount_name,
                        raw_payload={
                            "parentAddress": subaccount.parent_address,
                            "subaccountName": subaccount.subaccount_name,
                            "sourceWindow": window,
                            "sourceRank": rank,
                        },
                    )
                )

    return DiscoverySourceResult(
        fetched=len(selected_rows),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hyperliquid",
            "window": window,
            "sortMetric": settings.discovery_hyperliquid_sort_metric,
            "subaccountsEnabled": settings.discovery_import_subaccounts_enabled,
            "subaccountLookups": context.subaccount_lookups - subaccount_lookups_before,
            "subaccountLookupsSkipped": (
                context.subaccount_lookups_skipped - subaccount_lookups_skipped_before
            ),
        },
    )


async def fetch_hyperliquid_leaderboard_screen_source(
    *,
    limit: int,
    settings: Settings,
    context: DiscoveryFetchContext,
) -> DiscoverySourceResult:
    """Every leaderboard wallet that passes the configured screen.

    The windowed leaderboard sources read the top rows by PnL, which are mostly
    accounts too large to copy at our size. The screen instead filters the whole
    download on account size, month return, turnover, and track record. It returns
    all matches and lets the import take the first ``limit`` new ones per run, so
    later runs work through the rest. Subaccounts are not expanded: a lookup per
    match would cost more request budget than the screen saves.
    """

    source = HYPERLIQUID_SCREEN_SOURCE
    rows = await context.leaderboard_rows()
    matched_rows = screen_leaderboard_rows(rows, screen=leaderboard_screen(settings))
    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}

    for rank, row in enumerate(matched_rows, start=1):
        raw_address = row.get("ethAddress")
        if not isinstance(raw_address, str):
            skipped += 1
            add_count(skip_reasons, "missing_address")
            continue
        try:
            address = normalize_wallet_address(raw_address)
        except ValueError:
            skipped += 1
            add_count(skip_reasons, "invalid_address")
            continue

        performance = get_window(row, "month") or {}
        display_name = row.get("displayName") if isinstance(row.get("displayName"), str) else None
        candidates.append(
            DiscoveryCandidate(
                wallet_address=address,
                source=source,
                source_rank=rank,
                source_label=display_name or f"HL screen #{rank}",
                source_cohort="Screen",
                account_value=decimal_or_none(row.get("accountValue")),
                source_pnl=decimal_or_none(performance.get("pnl")),
                source_roi=decimal_or_none(performance.get("roi")),
                account_role="master",
                raw_payload=compact_leaderboard_payload(row, window="month"),
            )
        )

    return DiscoverySourceResult(
        fetched=len(matched_rows),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hyperliquid",
            "sourceType": "leaderboard_screen",
            "leaderboardRows": len(rows),
            "matchedRows": len(matched_rows),
            "maxNewPerRun": limit,
        },
        max_new=limit,
    )


def leaderboard_screen(settings: Settings) -> LeaderboardScreen:
    return LeaderboardScreen(
        min_account_value_usd=settings.discovery_hyperliquid_screen_min_account_value_usd,
        max_account_value_usd=settings.discovery_hyperliquid_screen_max_account_value_usd,
        min_month_pnl_usd=settings.discovery_hyperliquid_screen_min_month_pnl_usd,
        min_month_roi=settings.discovery_hyperliquid_screen_min_month_roi,
        max_month_roi=settings.discovery_hyperliquid_screen_max_month_roi,
        min_month_turnover=settings.discovery_hyperliquid_screen_min_month_turnover,
        max_month_turnover=settings.discovery_hyperliquid_screen_max_month_turnover,
        min_all_time_to_month_pnl_ratio=(
            settings.discovery_hyperliquid_screen_min_all_time_to_month_pnl_ratio
        ),
        require_positive_week_pnl=settings.discovery_hyperliquid_screen_require_positive_week_pnl,
    )


async def fetch_hyperliquid_builder_fills_source(
    *,
    limit: int,
    settings: Settings,
) -> DiscoverySourceResult:
    """Every user of the configured wallet apps who passes the screen.

    Like the leaderboard screen it returns all matches and lets the import take the
    first ``limit`` new ones per run.
    """

    source = HYPERLIQUID_BUILDER_FILLS_SOURCE
    builders = settings.discovery_hyperliquid_builder_fills_builders
    if not builders:
        raise DiscoverySourceUnavailableError("No wallet apps are configured for builder fills.")
    async with HyperliquidBuilderFillsClient(settings) as client:
        window = await read_builder_fills(
            client,
            builders=builders,
            days=settings.discovery_hyperliquid_builder_fills_days,
            fee_rate=float(settings.paper_copy_fee_rate),
            today=datetime.now(UTC).date(),
        )
    if window is None:
        raise DiscoverySourceUnavailableError("No builder fills files are published.")
    matches = screen_builder_users(
        window.users,
        screen=BuilderFillsScreen(
            min_active_days=settings.discovery_hyperliquid_builder_fills_min_active_days,
            min_closing_fills=settings.discovery_hyperliquid_builder_fills_min_closing_fills,
            min_net_pnl_usd=float(settings.discovery_hyperliquid_builder_fills_min_net_pnl_usd),
        ),
    )
    candidates: list[DiscoveryCandidate] = []
    skip_reasons: dict[str, int] = {}
    for rank, (raw_address, user) in enumerate(matches, start=1):
        try:
            address = normalize_wallet_address(raw_address)
        except ValueError:
            add_count(skip_reasons, "invalid_address")
            continue
        net_pnl = Decimal(str(round(user.net_pnl_usd, 2)))
        candidates.append(
            DiscoveryCandidate(
                wallet_address=address,
                source=source,
                source_rank=rank,
                source_label=f"{user.app} user #{rank}",
                source_cohort=user.app,
                source_pnl=net_pnl,
                raw_payload={
                    "app": user.app,
                    "activeDays": user.active_days,
                    "closingFills": user.closing_fills,
                    "volumeUsd": round(user.volume_usd, 2),
                    "netPnlUsd": str(net_pnl),
                },
            )
        )

    return DiscoverySourceResult(
        fetched=len(matches),
        skipped=len(matches) - len(candidates),
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hyperliquid",
            "sourceType": "builder_fills",
            "newestDay": window.newest_day.isoformat(),
            "days": settings.discovery_hyperliquid_builder_fills_days,
            # An app without a single file has a wrong address or has closed.
            "filesByApp": window.files_by_app,
            "fills": window.fills,
            "users": len(window.users),
            "matchedUsers": len(matches),
            "maxNewPerRun": limit,
        },
        max_new=limit,
    )


async def fetch_hyperliquid_vault_leaders_source(
    source: str,
    *,
    limit: int,
    settings: Settings,
    context: DiscoveryFetchContext,
) -> DiscoverySourceResult:
    window = HYPERLIQUID_VAULT_SOURCES[source]
    rows = await context.vault_rows()
    ranked_rows = sorted(
        [row for row in rows if isinstance(row, dict)],
        key=lambda row: vault_sort_value(row, window=window),
        reverse=True,
    )

    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}
    fetched = 0
    usable_rank = 0
    for row in ranked_rows:
        if usable_rank >= limit:
            break
        fetched += 1
        summary = row.get("summary")
        if not isinstance(summary, dict):
            skipped += 1
            add_count(skip_reasons, "missing_summary")
            continue
        if summary.get("isClosed") is True:
            skipped += 1
            add_count(skip_reasons, "closed_vault")
            continue
        if vault_relationship_type(summary) != "normal":
            skipped += 1
            add_count(skip_reasons, "non_normal_vault")
            continue

        vault_address = normalized_address_or_none(summary.get("vaultAddress"))
        leader_address = normalized_address_or_none(summary.get("leader"))
        if vault_address is None and leader_address is None:
            skipped += 1
            add_count(skip_reasons, "missing_or_invalid_address")
            continue

        tvl = vault_tvl(row)
        if tvl is None:
            skipped += 1
            add_count(skip_reasons, "missing_tvl")
            continue
        if vault_tvl_below_minimum(tvl, settings=settings):
            skipped += 1
            add_count(skip_reasons, "vault_tvl_below_min")
            continue

        usable_rank += 1
        rank = usable_rank
        vault_name = string_or_none(summary.get("name")) or f"Hyperliquid vault #{rank}"
        source_pnl = vault_pnl(row, window=window)
        if source_pnl is None and window == "month":
            source_pnl = vault_pnl(row, window="allTime")
        source_roi = vault_roi(row, window=window)
        if source_roi is None:
            source_roi = estimate_roi_percent(source_pnl, tvl)
        compact_payload = compact_vault_payload(row, rank=rank, window=window)

        if vault_address is not None:
            candidates.append(
                DiscoveryCandidate(
                    wallet_address=vault_address,
                    source=source,
                    source_rank=rank,
                    source_label=vault_source_label(vault_name, window=window, role="vault"),
                    source_cohort=vault_source_cohort(window=window, role="vault"),
                    account_value=tvl,
                    source_pnl=source_pnl,
                    source_roi=source_roi,
                    source_copy_score=decimal_or_none(row.get("apr")),
                    account_role="vault",
                    parent_address=leader_address,
                    subaccount_name=vault_name,
                    raw_payload=compact_payload,
                )
            )

        if leader_address is not None:
            candidates.append(
                DiscoveryCandidate(
                    wallet_address=leader_address,
                    source=source,
                    source_rank=rank,
                    source_label=vault_source_label(vault_name, window=window, role="leader"),
                    source_cohort=vault_source_cohort(window=window, role="vault_leader"),
                    account_value=tvl,
                    source_pnl=source_pnl,
                    source_roi=source_roi,
                    source_copy_score=decimal_or_none(row.get("apr")),
                    account_role="vault_leader",
                    parent_address=vault_address,
                    subaccount_name=vault_name,
                    raw_payload=compact_payload,
                )
            )

    return DiscoverySourceResult(
        fetched=fetched,
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hyperliquid",
            "source": "vaults",
            "window": window,
            "sortMetric": f"{window}_roi_then_tvl",
            "url": hyperliquid_vaults_url(settings),
        },
    )


async def fetch_hyperliquid_vault_rows(settings: Settings) -> list[Any]:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(hyperliquid_vaults_url(settings))
    if response.status_code >= 400:
        raise DiscoverySourceUnavailableError(
            f"Hyperliquid vault source request failed with status {response.status_code}."
        )
    payload = response.json()
    if not isinstance(payload, list):
        raise DiscoverySourceUnavailableError(
            "Hyperliquid vault source returned an unexpected shape."
        )
    return payload


def hyperliquid_vaults_url(settings: Settings) -> str:
    if settings.discovery_hyperliquid_vaults_url:
        return settings.discovery_hyperliquid_vaults_url
    network = "Testnet" if settings.hyperliquid_network == "testnet" else "Mainnet"
    return f"https://stats-data.hyperliquid.xyz/{network}/vaults"


async def fetch_hyperdash_source(
    source: str,
    *,
    limit: int,
    settings: Settings,
) -> DiscoverySourceResult:
    url = hyperdash_url_for_source(source, settings)
    if not url:
        raise DiscoverySourceUnavailableError(
            f"{source} is not configured. Set {HYPERDASH_URL_SETTINGS[source]} in backend config."
        )

    if should_use_hyperdash_graphql(url):
        return await fetch_hyperdash_graphql_source(source, url=url, limit=limit)

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(url)
    if response.status_code >= 400:
        raise DiscoverySourceUnavailableError(
            f"{source} request failed with status {response.status_code}."
        )

    payload = response.json()
    rows = extract_hyperdash_rows(payload)[:limit]
    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}

    for rank, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            skipped += 1
            add_count(skip_reasons, "invalid_source_row")
            continue
        address = extract_address(row)
        if address is None:
            skipped += 1
            add_count(skip_reasons, "missing_or_invalid_address")
            continue

        candidates.append(
            DiscoveryCandidate(
                wallet_address=address,
                source=source,
                source_rank=int_or_none(row.get("rank")) or rank,
                source_label=string_or_none(
                    row.get("displayName") or row.get("name") or row.get("label")
                ),
                source_cohort=string_or_none(row.get("cohort") or row.get("group") or source),
                account_value=decimal_or_none(
                    row.get("accountValue") or row.get("equity") or row.get("account_value")
                ),
                source_pnl=decimal_or_none(row.get("pnl") or row.get("roiUsd") or row.get("roi")),
                source_roi=decimal_or_none(row.get("pnlPct") or row.get("roiPct")),
                source_copy_score=decimal_or_none(row.get("copyScore") or row.get("copy_score")),
                account_role="master",
                raw_payload=row,
            )
        )

    return DiscoverySourceResult(
        fetched=len(rows),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={"provider": "hyperdash", "url": url},
    )


async def fetch_hypertracker_segment_source(
    source: str,
    *,
    limit: int,
    settings: Settings,
) -> DiscoverySourceResult:
    segment_id = HYPERTRACKER_SEGMENT_SOURCES[source]
    url = hypertracker_segment_wallets_url(source, settings)
    if not url:
        raise DiscoverySourceUnavailableError(
            "hypertracker source is not configured. Set discovery_hypertracker_static_base_url."
        )
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(url)
    if response.status_code >= 400:
        raise DiscoverySourceUnavailableError(
            f"{source} request failed with status {response.status_code}."
        )

    payload = response.json()
    if isinstance(payload, list):
        rows = payload
    else:
        rows = extract_hypertracker_rows(payload)
    rows = rows[:limit]
    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}

    for rank, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            skipped += 1
            add_count(skip_reasons, "invalid_source_row")
            continue
        candidate = hypertracker_segment_candidate(
            source=source,
            row=row,
            rank=rank,
        )
        if candidate is None:
            skipped += 1
            add_count(skip_reasons, "missing_or_invalid_address")
            continue
        candidates.append(candidate)

    return DiscoverySourceResult(
        fetched=len(rows),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hypertracker",
            "url": url,
            "segmentId": segment_id,
            "segmentSlug": HYPERTRACKER_SEGMENT_SLUGS[source],
            "sourceType": "segment_wallets",
        },
    )


async def fetch_hypertracker_leaderboard_source(
    source: str,
    *,
    limit: int,
    settings: Settings,
) -> DiscoverySourceResult:
    source_config = HYPERTRACKER_LEADERBOARD_SOURCES[source]
    url = hypertracker_leaderboard_url(source, settings)
    if not url:
        raise DiscoverySourceUnavailableError(
            "hypertracker source is not configured. Set discovery_hypertracker_static_base_url."
        )
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(url)
    if response.status_code >= 400:
        raise DiscoverySourceUnavailableError(
            f"{source} request failed with status {response.status_code}."
        )

    payload = response.json()
    rows = extract_hypertracker_rows(payload)[:limit]
    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}

    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            skipped += 1
            add_count(skip_reasons, "invalid_source_row")
            continue
        candidate = hypertracker_leaderboard_candidate(
            source=source,
            row=row,
            fallback_rank=index,
        )
        if candidate is None:
            skipped += 1
            add_count(skip_reasons, "missing_or_invalid_address")
            continue
        candidates.append(candidate)

    return DiscoverySourceResult(
        fetched=len(rows),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hypertracker",
            "url": url,
            "leaderboardSlug": source_config["slug"],
            "sourceType": "leaderboard",
        },
    )


async def fetch_hyperdash_graphql_source(
    source: str,
    *,
    url: str,
    limit: int,
) -> DiscoverySourceResult:
    if source in HYPERDASH_SYSTEM_GROUP_IDS:
        return await fetch_hyperdash_system_group_source(source, url=url, limit=limit)
    if source in HYPERDASH_PNL_COHORT_SOURCES:
        return await fetch_hyperdash_pnl_cohort_source(source, url=url, limit=limit)
    raise UnknownDiscoverySourceError(f"Unknown Hyperdash source: {source}")


async def fetch_hyperdash_system_group_source(
    source: str,
    *,
    url: str,
    limit: int,
) -> DiscoverySourceResult:
    group_id = HYPERDASH_SYSTEM_GROUP_IDS[source]
    payload = await post_hyperdash_graphql(
        operation_name="GetSystemGroupTraders",
        query=HYPERDASH_SYSTEM_GROUP_QUERY,
        variables={"groupId": group_id},
        referer=url,
    )
    rows = extract_path(payload, ("data", "getSystemGroupTraders"))
    if not isinstance(rows, list):
        rows = []

    candidates: list[DiscoveryCandidate] = []
    skipped = 0
    skip_reasons: dict[str, int] = {}
    for rank, row in enumerate(rows[:limit], start=1):
        if not isinstance(row, dict):
            skipped += 1
            add_count(skip_reasons, "invalid_source_row")
            continue
        candidate = hyperdash_system_group_candidate(
            source=source,
            row=row,
            rank=rank,
            group_id=group_id,
        )
        if candidate is None:
            skipped += 1
            add_count(skip_reasons, "missing_or_invalid_address")
            continue
        candidates.append(candidate)

    return DiscoverySourceResult(
        fetched=min(len(rows), limit),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hyperdash",
            "url": url,
            "graphqlUrl": HYPERDASH_GRAPHQL_URL,
            "groupId": group_id,
            "sourceType": "system_group",
        },
    )


async def fetch_hyperdash_pnl_cohort_source(
    source: str,
    *,
    url: str,
    limit: int,
) -> DiscoverySourceResult:
    cohort_id = hyperdash_cohort_id_from_url(url) or HYPERDASH_DEFAULT_COHORT_ID
    rows: list[Any] = []
    total_count: int | None = None
    skipped = 0
    offset = 0

    while len(rows) < limit:
        page_limit = min(HYPERDASH_GRAPHQL_PAGE_SIZE, limit - len(rows))
        payload = await post_hyperdash_graphql(
            operation_name="GetPnlCohort",
            query=HYPERDASH_PNL_COHORT_QUERY,
            variables={
                "id": cohort_id,
                "limit": page_limit,
                "offset": offset,
                "sortBy": HYPERDASH_DEFAULT_COHORT_SORT,
            },
            referer=url,
        )
        top_traders = extract_path(payload, ("data", "analytics", "pnlCohort", "topTraders"))
        if not isinstance(top_traders, dict):
            break

        page_rows = top_traders.get("traders")
        if not isinstance(page_rows, list) or not page_rows:
            break

        rows.extend(page_rows)
        total_count = int_or_none(top_traders.get("totalCount")) or total_count
        offset += len(page_rows)
        if not top_traders.get("hasMore"):
            break

    candidates: list[DiscoveryCandidate] = []
    skip_reasons: dict[str, int] = {}
    for rank, row in enumerate(rows[:limit], start=1):
        if not isinstance(row, dict):
            skipped += 1
            add_count(skip_reasons, "invalid_source_row")
            continue
        candidate = hyperdash_pnl_cohort_candidate(
            source=source,
            row=row,
            rank=rank,
            cohort_id=cohort_id,
        )
        if candidate is None:
            skipped += 1
            add_count(skip_reasons, "missing_or_invalid_address")
            continue
        candidates.append(candidate)

    return DiscoverySourceResult(
        fetched=len(rows[:limit]),
        skipped=skipped,
        skip_reasons=skip_reasons,
        candidates=candidates,
        metadata={
            "provider": "hyperdash",
            "url": url,
            "graphqlUrl": HYPERDASH_GRAPHQL_URL,
            "cohortId": cohort_id,
            "totalCount": total_count,
            "sourceType": "pnl_cohort",
        },
    )


async def post_hyperdash_graphql(
    *,
    operation_name: str,
    query: str,
    variables: dict[str, Any],
    referer: str,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://hyperdash.com",
        "Referer": referer or "https://hyperdash.com/explore",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
        ),
    }
    body = {
        "operationName": operation_name,
        "query": query,
        "variables": variables,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(HYPERDASH_GRAPHQL_URL, json=body, headers=headers)
    if response.status_code >= 400:
        raise DiscoverySourceUnavailableError(
            f"Hyperdash GraphQL request failed with status {response.status_code}."
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise DiscoverySourceUnavailableError("Hyperdash GraphQL returned invalid JSON.") from exc
    if payload.get("errors"):
        raise DiscoverySourceUnavailableError(
            f"Hyperdash GraphQL returned errors: {payload.get('errors')}"
        )
    return payload


def hyperdash_system_group_candidate(
    *,
    source: str,
    row: dict[str, Any],
    rank: int,
    group_id: str,
) -> DiscoveryCandidate | None:
    address = extract_address(row)
    if address is None:
        return None
    account_value = decimal_or_none(first_present(row, ("equity", "accountValue", "perpsEquity")))
    source_pnl = decimal_or_none(first_present(row, ("pnl", "perpPnl")))
    label = string_or_none(row.get("displayName")) or string_or_none(row.get("label"))

    return DiscoveryCandidate(
        wallet_address=address,
        source=source,
        source_rank=rank,
        source_label=label or f"Hyperdash {group_id} #{rank}",
        source_cohort=group_id,
        account_value=account_value,
        source_pnl=source_pnl,
        source_roi=estimate_roi_percent(source_pnl, account_value),
        source_copy_score=decimal_or_none(row.get("copyScore")),
        account_role="master",
        raw_payload=compact_hyperdash_system_group_payload(row, group_id=group_id, rank=rank),
    )


def hyperdash_pnl_cohort_candidate(
    *,
    source: str,
    row: dict[str, Any],
    rank: int,
    cohort_id: str,
) -> DiscoveryCandidate | None:
    address = extract_address(row)
    if address is None:
        return None
    account_value = decimal_or_none(row.get("accountValue"))
    source_pnl = decimal_or_none(row.get("perpPnl"))
    label = string_or_none(row.get("displayName")) or string_or_none(row.get("label"))

    return DiscoveryCandidate(
        wallet_address=address,
        source=source,
        source_rank=rank,
        source_label=label or f"Hyperdash {cohort_id} #{rank}",
        source_cohort=cohort_id,
        account_value=account_value,
        source_pnl=source_pnl,
        source_roi=estimate_roi_percent(source_pnl, account_value),
        source_copy_score=decimal_or_none(row.get("copyScore")),
        account_role="master",
        raw_payload=compact_hyperdash_cohort_payload(row, cohort_id=cohort_id, rank=rank),
    )


def hypertracker_segment_candidate(
    *,
    source: str,
    row: dict[str, Any],
    rank: int,
) -> DiscoveryCandidate | None:
    address = extract_address(row)
    if address is None:
        return None

    cohort = HYPERTRACKER_SEGMENT_COHORTS[source]
    account_value = decimal_or_none(first_present(row, ("totalEquity", "perpEquity")))
    source_pnl = decimal_or_none(row.get("perpPnl"))
    display_name = string_or_none(row.get("displayName"))

    return DiscoveryCandidate(
        wallet_address=address,
        source=source,
        source_rank=rank,
        source_label=display_name or f"HyperTracker {cohort} #{rank}",
        source_cohort=cohort,
        account_value=account_value,
        source_pnl=source_pnl,
        source_roi=estimate_roi_percent(source_pnl, account_value),
        account_role="master",
        raw_payload=compact_hypertracker_segment_payload(
            row,
            segment_id=HYPERTRACKER_SEGMENT_SOURCES[source],
            segment_slug=HYPERTRACKER_SEGMENT_SLUGS[source],
            rank=rank,
        ),
    )


def hypertracker_leaderboard_candidate(
    *,
    source: str,
    row: dict[str, Any],
    fallback_rank: int,
) -> DiscoveryCandidate | None:
    address = extract_address(row)
    if address is None:
        return None

    source_config = HYPERTRACKER_LEADERBOARD_SOURCES[source]
    profile = dict_field(row, "profile")
    rank = int_or_none(row.get("rank")) or fallback_rank
    account_value = decimal_or_none(first_present(row, ("totalEquity", "perpEquity")))
    if account_value is None:
        account_value = decimal_or_none(first_present(profile, ("totalEquity", "perpEquity")))
    source_pnl = decimal_or_none(row.get("avgPnl"))
    display_name = string_or_none(row.get("displayName")) or string_or_none(
        profile.get("displayName")
    )

    return DiscoveryCandidate(
        wallet_address=address,
        source=source,
        source_rank=rank,
        source_label=display_name or f"HyperTracker {source_config['cohort']} #{rank}",
        source_cohort=source_config["cohort"],
        account_value=account_value,
        source_pnl=source_pnl,
        source_roi=estimate_roi_percent(source_pnl, account_value),
        account_role="master",
        raw_payload=compact_hypertracker_leaderboard_payload(
            row,
            leaderboard_slug=source_config["slug"],
            rank=rank,
        ),
    )


async def upsert_discovery_candidates(
    session: AsyncSession,
    *,
    run_id: UUID,
    candidates: list[DiscoveryCandidate],
    readmit_archived_after_days: int = 30,
    readmit_recheck_hours: int = 0,
    retry_rejected_after_days: int = 0,
    max_new: int | None = None,
) -> DiscoveryUpsertResult:
    """Store the candidates no earlier import already settled.

    A wallet that is in the pool, is a candidate, or was archived recently is
    skipped. Two kinds of earlier verdict expire: an archived wallet past its
    cooldown and, when ``retry_rejected_after_days`` is positive, a rejection
    that old. Both are evaluated again from scratch. An archived wallet that is
    rejected again stays archived, so ``readmit_recheck_hours`` is the least time
    between two of its evaluations. ``max_new`` keeps only the first new
    candidates in the order the source ranked them.
    """

    deduped: dict[str, DiscoveryCandidate] = {}
    for candidate in candidates:
        if candidate.wallet_address not in deduped:
            deduped[candidate.wallet_address] = candidate
    duplicate_candidate_count = len(candidates) - len(deduped)
    skip_reasons: dict[str, int] = {}
    add_count(skip_reasons, "duplicate_in_source", duplicate_candidate_count)
    if not deduped:
        return DiscoveryUpsertResult(
            inserted=0,
            updated=0,
            skipped=duplicate_candidate_count,
            skip_reasons=skip_reasons,
        )

    addresses = list(deduped.keys())
    existing_candidate_result = await session.execute(
        select(DiscoveryWalletCandidate.wallet_address).where(
            DiscoveryWalletCandidate.wallet_address.in_(addresses),
        )
    )
    existing_candidate_addresses = set(existing_candidate_result.scalars().all())
    existing_pool_result = await session.execute(
        select(WatchedWallet.address, WatchedWallet.archived_at).where(
            WatchedWallet.address.in_(addresses)
        )
    )
    readmit_cutoff = datetime.now(UTC) - timedelta(days=readmit_archived_after_days)
    existing_pool_addresses: set[str] = set()
    archived_cooldown_addresses: set[str] = set()
    readmittable_addresses: set[str] = set()
    for address, archived_at in existing_pool_result.all():
        if archived_at is None:
            existing_pool_addresses.add(address)
        elif archived_at <= readmit_cutoff:
            readmittable_addresses.add(address)
        else:
            archived_cooldown_addresses.add(address)
    recently_checked_addresses = await load_recently_checked_addresses(
        session,
        addresses=sorted(readmittable_addresses),
        recheck_hours=readmit_recheck_hours,
    )
    readmittable_addresses -= recently_checked_addresses
    if readmittable_addresses:
        # Archived wallets past the cooldown are evaluated again from scratch.
        await session.execute(
            delete(DiscoveryWalletCandidate).where(
                DiscoveryWalletCandidate.wallet_address.in_(readmittable_addresses)
            )
        )
        existing_candidate_addresses -= readmittable_addresses
    ignored_addresses = await load_ignored_wallet_addresses(session)
    address_set = set(addresses)
    retryable_addresses = await load_retryable_rejected_addresses(
        session,
        addresses=sorted(
            existing_candidate_addresses
            - existing_pool_addresses
            - archived_cooldown_addresses
            - recently_checked_addresses
            - ignored_addresses
        ),
        retry_rejected_after_days=retry_rejected_after_days,
    )
    if max_new is not None:
        # Only retries that fit in this run lose their old verdict.
        retryable_addresses = retryable_addresses_within_limit(
            deduped,
            retryable_addresses=retryable_addresses,
            settled_addresses=(
                existing_candidate_addresses
                | existing_pool_addresses
                | archived_cooldown_addresses
                | ignored_addresses
            ),
            max_new=max_new,
        )
    if retryable_addresses:
        await session.execute(
            delete(DiscoveryWalletCandidate).where(
                DiscoveryWalletCandidate.wallet_address.in_(retryable_addresses)
            )
        )
        existing_candidate_addresses -= retryable_addresses
    already_pool = existing_pool_addresses & address_set
    already_candidate = (
        existing_candidate_addresses
        - existing_pool_addresses
        - archived_cooldown_addresses
        - recently_checked_addresses
    ) & address_set
    ignored_candidates = ignored_addresses & address_set
    add_count(skip_reasons, "already_in_pool", len(already_pool))
    add_count(skip_reasons, "archived_cooldown", len(archived_cooldown_addresses & address_set))
    add_count(skip_reasons, "archived_recently_checked", len(recently_checked_addresses))
    add_count(skip_reasons, "already_in_candidates", len(already_candidate))
    add_count(skip_reasons, "ignored_wallet", len(ignored_candidates))
    skipped_addresses = (
        existing_candidate_addresses
        | existing_pool_addresses
        | archived_cooldown_addresses
        | ignored_candidates
    )
    new_candidates = [
        candidate for address, candidate in deduped.items() if address not in skipped_addresses
    ]
    if max_new is not None and len(new_candidates) > max_new:
        add_count(skip_reasons, "over_new_candidate_limit", len(new_candidates) - max_new)
        new_candidates = new_candidates[:max_new]
    if not new_candidates:
        return DiscoveryUpsertResult(
            inserted=0,
            updated=0,
            skipped=sum(skip_reasons.values()),
            skip_reasons=skip_reasons,
        )
    skipped = sum(skip_reasons.values())

    records = [discovery_candidate_record(candidate, run_id=run_id) for candidate in new_candidates]
    stmt = (
        insert(DiscoveryWalletCandidate)
        .values(records)
        .on_conflict_do_nothing(
            constraint="ux_discovery_candidates_source_wallet",
        )
        .returning(DiscoveryWalletCandidate.wallet_address)
    )
    result = await session.execute(stmt)
    inserted = len(result.scalars().all())

    insert_conflicts = len(new_candidates) - inserted
    add_count(skip_reasons, "insert_conflict", insert_conflicts)
    skipped += insert_conflicts
    updated = 0
    return DiscoveryUpsertResult(
        inserted=inserted,
        updated=updated,
        skipped=skipped,
        skip_reasons=skip_reasons,
        retried=len(retryable_addresses),
    )


async def load_recently_checked_addresses(
    session: AsyncSession,
    *,
    addresses: list[str],
    recheck_hours: int,
) -> set[str]:
    """Addresses with a candidate row evaluated or queued within the last hours.

    A promoted row is the verdict from before the wallet was archived, and a
    failed backfill gave no verdict, so neither counts.
    """

    if recheck_hours <= 0 or not addresses:
        return set()
    cutoff = datetime.now(UTC) - timedelta(hours=recheck_hours)
    result = await session.execute(
        select(DiscoveryWalletCandidate.wallet_address)
        .where(
            DiscoveryWalletCandidate.wallet_address.in_(addresses),
            DiscoveryWalletCandidate.status != "promoted",
            DiscoveryWalletCandidate.backfill_status != "failed",
            DiscoveryWalletCandidate.updated_at > cutoff,
        )
        .distinct()
    )
    return set(result.scalars().all())


async def load_retryable_rejected_addresses(
    session: AsyncSession,
    *,
    addresses: list[str],
    retry_rejected_after_days: int,
) -> set[str]:
    """Addresses whose every candidate row is a rejection older than the retry interval.

    Rejections rest on conditions that change, such as a short trade history or a
    negative month, so a wallet a source still lists gets another evaluation.
    """

    if retry_rejected_after_days <= 0 or not addresses:
        return set()
    cutoff = datetime.now(UTC) - timedelta(days=retry_rejected_after_days)
    result = await session.execute(
        select(DiscoveryWalletCandidate.wallet_address)
        .where(DiscoveryWalletCandidate.wallet_address.in_(addresses))
        .group_by(DiscoveryWalletCandidate.wallet_address)
        .having(
            func.bool_and(DiscoveryWalletCandidate.status == "rejected"),
            func.max(DiscoveryWalletCandidate.updated_at) <= cutoff,
        )
    )
    return set(result.scalars().all())


def retryable_addresses_within_limit(
    candidates: dict[str, DiscoveryCandidate],
    *,
    retryable_addresses: set[str],
    settled_addresses: set[str],
    max_new: int,
) -> set[str]:
    """The retryable addresses among the first ``max_new`` candidates a run can take."""

    within_limit: set[str] = set()
    taken = 0
    for address in candidates:
        if taken >= max_new:
            break
        if address in retryable_addresses:
            within_limit.add(address)
        elif address in settled_addresses:
            continue
        taken += 1
    return within_limit


async def list_discovery_candidates(
    session: AsyncSession,
    *,
    source: str | None = None,
    status: str | None = None,
    query: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> DiscoveryCandidateListResponse:
    filters = []
    if source:
        filters.append(DiscoveryWalletCandidate.source == source)
    if status:
        filters.append(DiscoveryWalletCandidate.status == status)
    if query:
        pattern = f"%{query.strip()}%"
        filters.append(
            or_(
                DiscoveryWalletCandidate.wallet_address.ilike(pattern),
                DiscoveryWalletCandidate.source_label.ilike(pattern),
                DiscoveryWalletCandidate.source_cohort.ilike(pattern),
            )
        )

    total = await session.scalar(
        select(func.count()).select_from(DiscoveryWalletCandidate).where(*filters)
    )
    result = await session.execute(
        select(DiscoveryWalletCandidate)
        .where(*filters)
        .order_by(
            DiscoveryWalletCandidate.last_seen_at.desc(),
            DiscoveryWalletCandidate.source.asc(),
            DiscoveryWalletCandidate.source_rank.asc().nulls_last(),
        )
        .limit(limit)
        .offset(offset)
    )
    return DiscoveryCandidateListResponse(
        items=list(result.scalars().all()),
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )


async def list_discovery_runs(
    session: AsyncSession,
    *,
    source: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> DiscoveryImportRunListResponse:
    filters = []
    if source:
        filters.append(DiscoveryImportRun.source == source)
    if status:
        filters.append(DiscoveryImportRun.status == status)

    total = await session.scalar(
        select(func.count()).select_from(DiscoveryImportRun).where(*filters)
    )
    result = await session.execute(
        select(DiscoveryImportRun)
        .where(*filters)
        .order_by(DiscoveryImportRun.started_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return DiscoveryImportRunListResponse(
        items=list(result.scalars().all()),
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )


async def backfill_discovery_candidates(
    session: AsyncSession,
    *,
    source: str | None,
    run_ids: list[UUID] | None = None,
    limit: int,
    retry_failed: bool,
    settings: Settings,
    progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> DiscoveryBackfillResponse:
    filters = [
        DiscoveryWalletCandidate.status == "accepted",
    ]
    if retry_failed:
        filters.append(
            or_(awaiting_backfill(), DiscoveryWalletCandidate.backfill_status == "failed")
        )
    else:
        filters.append(awaiting_backfill())
    if source:
        filters.append(DiscoveryWalletCandidate.source == source)
    if run_ids is not None:
        if not run_ids:
            return DiscoveryBackfillResponse(
                scanned=0,
                backfilled=0,
                accepted=0,
                rejected=0,
                promoted=0,
                pool_inserted=0,
                pool_duplicate=0,
                failed=0,
                skipped=0,
                reject_reasons={},
                items=[],
            )
        filters.append(DiscoveryWalletCandidate.last_import_run_id.in_(run_ids))

    result = await session.execute(
        select(DiscoveryWalletCandidate.id)
        .where(*filters)
        .order_by(
            DiscoveryWalletCandidate.last_backfilled_at.asc().nulls_first(),
            DiscoveryWalletCandidate.last_seen_at.desc(),
            DiscoveryWalletCandidate.source_rank.asc().nulls_last(),
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    candidate_ids = list(result.scalars().all())

    items: list[DiscoveryBackfillItem] = []
    reject_reasons: dict[str, int] = {}
    accepted = 0
    rejected = 0
    failed = 0
    backfilled = 0
    promoted = 0
    pool_inserted = 0
    pool_duplicate = 0
    skipped = 0

    async with HyperliquidClient(settings) as hyperliquid_client:
        for candidate_id in candidate_ids:
            # Loaded one at a time: the rollback after a failure expires every loaded model.
            candidate = await session.get(DiscoveryWalletCandidate, candidate_id)
            if candidate is None:
                skipped += 1
                continue
            candidate_error_item = backfill_error_item_from_candidate(candidate)
            if progress_callback is not None:
                await progress_callback(
                    {
                        "event": "candidate_started",
                        "walletAddress": candidate.wallet_address,
                        "label": f"Backfilling {short_wallet_address(candidate.wallet_address)}.",
                    }
                )
            candidate.backfill_status = "running"
            candidate.backfill_error = None
            # Taking over a cut off check changes nothing else, and its old time would let
            # another run take it as well.
            candidate.updated_at = datetime.now(UTC)
            await session.commit()

            try:
                # The equity curve costs one light request, while fills cost weight per
                # row returned, so candidates it rejects never fetch their fills.
                equity = await fetch_wallet_equity_metrics(
                    hyperliquid_client,
                    address=candidate.wallet_address,
                    settings=settings,
                )
                fetched = inserted = duplicate = 0
                fills_fetched_at: datetime | None = None
                equity_rejection = evaluate_candidate_equity(equity, settings=settings)
                if candidate.account_value is None and equity.latest_total_value_usd is not None:
                    # The prefilter could not judge the size of an unknown account.
                    candidate.account_value = equity.latest_total_value_usd
                    equity_rejection = equity_rejection or evaluate_account_value(
                        candidate.account_value, settings=settings
                    )
                if equity_rejection is not None:
                    metrics = replace(
                        EMPTY_CANDIDATE_TRADE_METRICS,
                        max_drawdown_pct=equity.max_drawdown_pct,
                    )
                    decision = equity_rejection
                else:
                    import_result = await import_address_fills(
                        session=session,
                        address=candidate.wallet_address,
                        payload=WalletFillImportRequest(
                            days=settings.discovery_candidate_backfill_days,
                            max_pages=settings.discovery_candidate_backfill_max_pages,
                            target_fills=settings.discovery_candidate_backfill_target_fills,
                        ),
                        client=hyperliquid_client,
                    )
                    fetched = import_result.fetched
                    inserted = import_result.inserted
                    duplicate = import_result.duplicate
                    # Where the stored history ends, so the pool continues from there.
                    fills_fetched_at = datetime.fromtimestamp(
                        (import_result.history_end_ms or import_result.end_time_ms) / 1000,
                        tz=UTC,
                    )
                    metrics = await load_candidate_trade_metrics(
                        session,
                        address=candidate.wallet_address,
                        equity=equity,
                        settings=settings,
                    )
                    decision = evaluate_candidate_trade_quality(metrics, settings=settings)
                    if decision.status == "accepted":
                        # Scoring reads the curve from here instead of fetching it again.
                        await store_wallet_equity_metrics(
                            session,
                            address=candidate.wallet_address,
                            metrics=equity,
                            fetched_at=datetime.now(UTC),
                        )
                update_candidate_backfill_state(
                    candidate,
                    metrics=metrics,
                    fetched=fetched,
                    inserted=inserted,
                    duplicate=duplicate,
                    decision=decision,
                    backfilled_at=fills_fetched_at,
                )

                backfilled += 1
                pool_action: str | None = None
                if decision.status == "accepted":
                    accepted += 1
                    pool_action = await promote_backfilled_candidate_to_pool(
                        session,
                        candidate,
                        settings=settings,
                    )
                    if pool_action in {"inserted", "existing_pool_wallet"}:
                        promoted += 1
                    if pool_action == "inserted":
                        pool_inserted += 1
                    elif pool_action == "existing_pool_wallet":
                        pool_duplicate += 1
                else:
                    rejected += 1
                    reason = decision.fail_reason or "unknown"
                    reject_reasons[reason] = reject_reasons.get(reason, 0) + 1
                    await delete_rejected_candidate_data(session, candidate.wallet_address)
                await session.commit()
                items.append(
                    backfill_item_from_candidate(
                        candidate,
                        fetched=fetched,
                        inserted=inserted,
                        duplicate=duplicate,
                        pool_action=pool_action,
                    )
                )
                if progress_callback is not None:
                    await progress_callback(
                        {
                            "event": "candidate_finished",
                            "walletAddress": candidate.wallet_address,
                            "label": (
                                f"Finished {short_wallet_address(candidate.wallet_address)}: "
                                f"{inserted} new fills, {duplicate} duplicates."
                            ),
                        }
                    )
            except OperationCanceledError:
                await session.rollback()
                raise
            except FillImportStorageLimitError as exc:
                await session.rollback()
                failed += 1
                await mark_candidate_backfill_failed(
                    session,
                    candidate_id=candidate_id,
                    error=str(exc) or exc.__class__.__name__,
                )
                failed_item = candidate_error_item(error=str(exc))
                items.append(failed_item)
                if progress_callback is not None:
                    await progress_callback(
                        {
                            "event": "candidate_failed",
                            "walletAddress": failed_item.wallet_address,
                            "label": "Backfill stopped because database storage is too low.",
                        }
                    )
                break
            except HyperliquidRateLimitError as exc:
                await session.rollback()
                failed += 1
                await mark_candidate_backfill_failed(
                    session,
                    candidate_id=candidate_id,
                    error=str(exc) or exc.__class__.__name__,
                )
                failed_item = candidate_error_item(error=str(exc))
                items.append(failed_item)
                if progress_callback is not None:
                    await progress_callback(
                        {
                            "event": "candidate_failed",
                            "walletAddress": failed_item.wallet_address,
                            "label": (
                                "Backfill paused because Hyperliquid rate limited the request."
                            ),
                        }
                    )
                break
            except Exception as exc:
                await session.rollback()
                failed += 1
                await mark_candidate_backfill_failed(
                    session,
                    candidate_id=candidate_id,
                    error=str(exc) or exc.__class__.__name__,
                )
                failed_item = candidate_error_item(error=str(exc))
                items.append(failed_item)
                if progress_callback is not None:
                    await progress_callback(
                        {
                            "event": "candidate_failed",
                            "walletAddress": failed_item.wallet_address,
                            "label": (
                                f"Backfill failed for "
                                f"{short_wallet_address(failed_item.wallet_address)}."
                            ),
                        }
                    )

    return DiscoveryBackfillResponse(
        scanned=len(candidate_ids),
        backfilled=backfilled,
        accepted=accepted,
        rejected=rejected,
        promoted=promoted,
        pool_inserted=pool_inserted,
        pool_duplicate=pool_duplicate,
        failed=failed,
        skipped=skipped,
        reject_reasons=reject_reasons,
        items=items,
    )


def awaiting_backfill() -> ColumnElement[bool]:
    """Candidates never checked, and those whose check was cut off."""

    return or_(
        DiscoveryWalletCandidate.backfill_status == "not_started",
        and_(
            DiscoveryWalletCandidate.backfill_status == "running",
            DiscoveryWalletCandidate.updated_at < datetime.now(UTC) - INTERRUPTED_BACKFILL_AFTER,
        ),
    )


async def count_unbackfilled_accepted_candidates(session: AsyncSession) -> int:
    value = await session.scalar(
        select(func.count()).where(
            DiscoveryWalletCandidate.status == "accepted",
            awaiting_backfill(),
        )
    )
    return int(value or 0)


async def backfill_all_discovery_candidates(
    session: AsyncSession,
    *,
    run_ids: list[UUID] | None,
    settings: Settings,
    progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> DiscoveryBackfillResponse:
    totals = DiscoveryBackfillResponse(
        scanned=0,
        backfilled=0,
        accepted=0,
        rejected=0,
        promoted=0,
        pool_inserted=0,
        pool_duplicate=0,
        failed=0,
        skipped=0,
        reject_reasons={},
        items=[],
    )
    batch_limit = settings.discovery_candidate_backfill_batch_size

    while True:
        batch = await backfill_discovery_candidates(
            session,
            source=None,
            run_ids=run_ids,
            limit=batch_limit,
            retry_failed=False,
            settings=settings,
            progress_callback=progress_callback,
        )
        totals.scanned += batch.scanned
        totals.backfilled += batch.backfilled
        totals.accepted += batch.accepted
        totals.rejected += batch.rejected
        totals.promoted += batch.promoted
        totals.pool_inserted += batch.pool_inserted
        totals.pool_duplicate += batch.pool_duplicate
        totals.failed += batch.failed
        totals.skipped += batch.skipped
        totals.items.extend(batch.items)
        for reason, count in batch.reject_reasons.items():
            totals.reject_reasons[reason] = totals.reject_reasons.get(reason, 0) + count

        if batch.scanned == 0:
            break
        if batch.failed > 0 and batch.backfilled == 0:
            break
        if batch.scanned < batch_limit:
            break

    return totals


async def promote_backfilled_candidate_to_pool(
    session: AsyncSession,
    candidate: DiscoveryWalletCandidate,
    *,
    settings: Settings,
) -> str:
    labels = await unique_wallet_labels(
        session, {candidate.wallet_address: wallet_label_from_candidate(candidate)}
    )
    # No conflict target: a label taken by a concurrent insert skips the row as
    # well, and the candidate stays accepted for the next run.
    stmt = (
        insert(WatchedWallet)
        .values(
            [
                watched_wallet_record_from_candidate(
                    candidate, label=labels[candidate.wallet_address]
                )
            ]
        )
        .on_conflict_do_nothing()
        .returning(WatchedWallet.address)
    )
    result = await session.execute(stmt)
    inserted_address = result.scalar_one_or_none()
    pool_action = "inserted" if inserted_address else "existing_pool_wallet"
    if inserted_address is None:
        exists = await session.scalar(
            select(WatchedWallet.address).where(WatchedWallet.address == candidate.wallet_address)
        )
        if exists is None:
            return "insert_conflict"
        if await readmit_archived_wallets(session, addresses=[candidate.wallet_address]):
            pool_action = "inserted"

    now = datetime.now(UTC)
    candidate.status = "promoted"
    candidate.fail_reason = None
    candidate.promoted_at = now
    candidate.updated_at = now
    await mark_promoted_wallets_polled(session, [candidate], settings=settings)
    return pool_action


def candidate_backfill_covers_pool_import(settings: Settings) -> bool:
    """Whether a candidate backfill fetches at least what a first pool import would."""

    return (
        settings.discovery_candidate_backfill_days >= settings.pool_fill_import_days
        and settings.discovery_candidate_backfill_max_pages >= settings.pool_fill_import_max_pages
        and settings.discovery_candidate_backfill_target_fills
        >= target_fills_for_pages(settings.pool_fill_import_max_pages)
    )


async def mark_promoted_wallets_polled(
    session: AsyncSession,
    candidates: Sequence[DiscoveryWalletCandidate],
    *,
    settings: Settings,
) -> None:
    """Count a successful candidate backfill as the promoted wallet's latest pool poll.

    The backfill fetched the fill window a first pool import would fetch, so the
    pool import continues from it instead of downloading that history again.
    """

    if not candidate_backfill_covers_pool_import(settings):
        return
    for candidate in candidates:
        polled_at = candidate.last_backfilled_at
        if candidate.backfill_status != "succeeded" or polled_at is None:
            continue
        latest_fill_ms = (
            select(func.max(WalletFill.timestamp_ms))
            .where(WalletFill.wallet_address == candidate.wallet_address)
            .scalar_subquery()
        )
        await session.execute(
            update(WatchedWallet)
            .where(WatchedWallet.address == candidate.wallet_address)
            .values(
                last_polled_at=func.greatest(WatchedWallet.last_polled_at, polled_at),
                last_seen_fill_at=func.greatest(
                    WatchedWallet.last_seen_fill_at,
                    func.to_timestamp(latest_fill_ms / 1000.0),
                ),
            )
        )


async def delete_rejected_candidate_data(session: AsyncSession, wallet_address: str) -> int:
    exists = await session.scalar(
        select(WatchedWallet.address).where(WatchedWallet.address == wallet_address)
    )
    if exists is not None:
        return 0
    return await delete_wallet_data_rows(session, addresses=[wallet_address])


async def promote_discovery_candidates(
    session: AsyncSession,
    *,
    source: str | None,
    limit: int,
    require_backfill: bool,
    settings: Settings,
) -> DiscoveryPromoteResponse:
    filters = [DiscoveryWalletCandidate.status == "accepted"]
    if source:
        filters.append(DiscoveryWalletCandidate.source == source)
    if require_backfill:
        filters.append(DiscoveryWalletCandidate.backfill_status == "succeeded")

    result = await session.execute(
        select(DiscoveryWalletCandidate)
        .where(*filters)
        .order_by(
            DiscoveryWalletCandidate.last_backfilled_at.desc().nulls_last(),
            DiscoveryWalletCandidate.last_seen_at.desc(),
            DiscoveryWalletCandidate.source_rank.asc().nulls_last(),
        )
        .limit(limit)
    )
    candidates = list(result.scalars().all())
    if not candidates:
        return DiscoveryPromoteResponse(
            scanned=0,
            promoted=0,
            inserted=0,
            duplicate=0,
            skipped=0,
            items=[],
        )

    addresses = [candidate.wallet_address for candidate in candidates]
    readmitted_addresses = await readmit_archived_wallets(session, addresses=addresses)
    existing_result = await session.execute(
        select(WatchedWallet.address).where(WatchedWallet.address.in_(addresses))
    )
    existing_addresses = set(existing_result.scalars().all()) - readmitted_addresses

    new_candidates = {
        candidate.wallet_address: candidate
        for candidate in candidates
        if candidate.wallet_address not in existing_addresses
        and candidate.wallet_address not in readmitted_addresses
    }
    labels = await unique_wallet_labels(
        session,
        {
            address: wallet_label_from_candidate(candidate)
            for address, candidate in new_candidates.items()
        },
    )
    records = [
        watched_wallet_record_from_candidate(candidate, label=labels[address])
        for address, candidate in new_candidates.items()
    ]
    inserted_addresses: set[str] = set()
    if records:
        # No conflict target: a label taken by a concurrent insert skips the
        # row as well, and the candidate stays accepted for the next run.
        stmt = (
            insert(WatchedWallet)
            .values(records)
            .on_conflict_do_nothing()
            .returning(WatchedWallet.address)
        )
        insert_result = await session.execute(stmt)
        inserted_addresses = set(insert_result.scalars().all())
    inserted_addresses |= readmitted_addresses

    promoted = 0
    duplicate = 0
    items: list[DiscoveryPromoteItem] = []
    promoted_candidates: list[DiscoveryWalletCandidate] = []
    now = datetime.now(UTC)

    for candidate in candidates:
        already_in_pool = candidate.wallet_address in existing_addresses
        was_inserted = candidate.wallet_address in inserted_addresses
        if already_in_pool or was_inserted:
            promoted += 1
            promoted_candidates.append(candidate)
            if already_in_pool:
                duplicate += 1
            candidate.status = "promoted"
            candidate.fail_reason = None
            candidate.promoted_at = now
            candidate.updated_at = now
            items.append(
                DiscoveryPromoteItem(
                    wallet_address=candidate.wallet_address,
                    source=candidate.source,
                    action="existing_pool_wallet" if already_in_pool else "inserted",
                    label=labels.get(
                        candidate.wallet_address, wallet_label_from_candidate(candidate)
                    ),
                    already_in_pool=already_in_pool,
                )
            )
        else:
            items.append(
                DiscoveryPromoteItem(
                    wallet_address=candidate.wallet_address,
                    source=candidate.source,
                    action="skipped",
                    label=wallet_label_from_candidate(candidate),
                    already_in_pool=False,
                    reason="insert_conflict",
                )
            )

    await mark_promoted_wallets_polled(session, promoted_candidates, settings=settings)
    await session.commit()
    inserted = len(inserted_addresses)
    skipped = len(candidates) - promoted
    return DiscoveryPromoteResponse(
        scanned=len(candidates),
        promoted=promoted,
        inserted=inserted,
        duplicate=duplicate,
        skipped=skipped,
        items=items,
    )


async def promote_all_discovery_candidates(
    session: AsyncSession,
    *,
    source: str | None,
    limit: int,
    require_backfill: bool,
    max_batches: int,
    settings: Settings,
) -> DiscoveryPromoteResponse:
    totals = DiscoveryPromoteResponse(
        scanned=0,
        promoted=0,
        inserted=0,
        duplicate=0,
        skipped=0,
        items=[],
    )

    for _ in range(max_batches):
        batch = await promote_discovery_candidates(
            session,
            source=source,
            limit=limit,
            require_backfill=require_backfill,
            settings=settings,
        )
        totals.scanned += batch.scanned
        totals.promoted += batch.promoted
        totals.inserted += batch.inserted
        totals.duplicate += batch.duplicate
        totals.skipped += batch.skipped
        totals.items.extend(batch.items)

        if batch.scanned == 0:
            break
        if batch.promoted <= 0:
            break
        if batch.scanned < limit:
            break

    return totals


async def readmit_archived_wallets(session: AsyncSession, *, addresses: list[str]) -> set[str]:
    """Return archived wallets that passed discovery again to the active pool."""

    if not addresses:
        return set()
    result = await session.execute(
        update(WatchedWallet)
        .where(
            WatchedWallet.address.in_(addresses),
            WatchedWallet.archived_at.is_not(None),
        )
        .values(
            archived_at=None,
            archive_reason=None,
            enabled=True,
            polling_tier="pool",
        )
        .returning(WatchedWallet.address)
    )
    return {str(address) for address in result.scalars().all()}


def watched_wallet_record_from_candidate(
    candidate: DiscoveryWalletCandidate,
    *,
    label: str,
) -> dict[str, Any]:
    return {
        "address": candidate.wallet_address,
        "label": label,
        "enabled": True,
        "eligible": False,
        "copy_enabled": False,
        "polling_tier": "pool",
        "notes": wallet_notes_from_candidate(candidate),
    }


def wallet_label_from_candidate(candidate: DiscoveryWalletCandidate) -> str:
    """The name the source gives the wallet, before it is made unique in the pool."""

    source_label = normalize_wallet_label(candidate.source_label)
    if source_label:
        return source_label[:MAX_WALLET_LABEL_LENGTH]
    if candidate.source_rank is not None:
        return f"{candidate.source} #{candidate.source_rank}"[:MAX_WALLET_LABEL_LENGTH]
    return candidate.source[:MAX_WALLET_LABEL_LENGTH]


def wallet_notes_from_candidate(candidate: DiscoveryWalletCandidate) -> str:
    parts = [
        f"Promoted from discovery source {candidate.source}.",
    ]
    if candidate.source_rank is not None:
        parts.append(f"Source rank: {candidate.source_rank}.")
    if candidate.source_cohort:
        parts.append(f"Source cohort: {candidate.source_cohort}.")
    if candidate.account_role == "subaccount" and candidate.parent_address:
        parts.append(f"Parent master wallet: {candidate.parent_address}.")
    if candidate.account_role == "vault" and candidate.parent_address:
        parts.append(f"Vault leader wallet: {candidate.parent_address}.")
    if candidate.account_role == "vault_leader" and candidate.parent_address:
        parts.append(f"Managed vault wallet: {candidate.parent_address}.")
    if candidate.subaccount_name:
        label = (
            "Vault name"
            if candidate.account_role in {"vault", "vault_leader"}
            else "Subaccount name"
        )
        parts.append(f"{label}: {candidate.subaccount_name}.")
    if candidate.source_pnl is not None:
        parts.append(f"Source PnL: {candidate.source_pnl}.")
    if candidate.source_roi is not None:
        parts.append(f"Source ROI: {candidate.source_roi}.")
    if candidate.source_copy_score is not None:
        parts.append(f"Source copy score: {candidate.source_copy_score}.")
    if candidate.closed_trade_count:
        parts.append(
            f"Discovery backfill: {candidate.closed_trade_count} closed trades, "
            f"net PnL {candidate.net_pnl_usd}."
        )
    return " ".join(parts)


async def load_candidate_trade_metrics(
    session: AsyncSession,
    *,
    address: str,
    equity: WalletEquityMetrics,
    settings: Settings,
) -> CandidateTradeMetrics:
    """Measure a candidate on the window, trades, copy size and copy cost the score uses.

    Without readable equity history the drawdown and copy size stay unknown and the
    candidate is not rejected for them; scoring applies its own fallback later.
    """

    now = datetime.now(UTC)
    window_start_ms = int((now - timedelta(days=settings.scoring_window_days)).timestamp() * 1000)
    start_24h_ms = int((now - timedelta(days=1)).timestamp() * 1000)
    start_7d_ms = int((now - timedelta(days=7)).timestamp() * 1000)
    fill_count = int(
        await session.scalar(
            select(func.count())
            .select_from(WalletFill)
            .where(
                WalletFill.wallet_address == address,
                WalletFill.timestamp_ms >= window_start_ms,
            )
        )
        or 0
    )
    # The whole stored history, so a trade opened before the window keeps its entry.
    trades_by_wallet = await reconstruct_wallet_trades(
        session,
        window_start_ms=0,
        start_24h_ms=start_24h_ms,
        start_7d_ms=start_7d_ms,
        include_disabled=True,
        wallet_address=address,
    )
    trades = wallet_trades_in_window(
        trades_by_wallet.get(address, ReconstructedWalletTrades(wallet_address=address)),
        window_start_ms=window_start_ms,
        start_24h_ms=start_24h_ms,
        start_7d_ms=start_7d_ms,
    )
    copy_fit = await measure_copy_fit(session, trades=trades, equity=equity, settings=settings)
    closed_trade_count = trades.closed_trade_count
    ignored_fill_count = trades.unmatched_close_fill_count + trades.preexisting_open_fill_count
    profit_factor = calculate_profit_factor(trades.gross_profit_usd, trades.gross_loss_usd)
    win_rate = (
        Decimal(trades.winning_trade_count) / Decimal(closed_trade_count)
        if closed_trade_count > 0
        else None
    )
    return CandidateTradeMetrics(
        fill_count=fill_count,
        closed_trade_count=closed_trade_count,
        open_trade_count=trades.open_trade_count,
        ignored_fill_count=ignored_fill_count,
        net_pnl_usd=trades.net_pnl_usd,
        profit_factor=profit_factor,
        win_rate=win_rate,
        max_drawdown_pct=equity.max_drawdown_pct if equity.is_ok else None,
        average_trade_notional_usd=trades.average_trade_notional_usd,
        last_trade_time_ms=trades.last_trade_time_ms,
        copy_size_ratio=copy_fit.copy_size_ratio,
        cost_coverage_ratio=copy_fit.cost_coverage_ratio,
    )


def evaluate_candidate_equity(
    equity: WalletEquityMetrics,
    *,
    settings: Settings,
) -> PrefilterDecision | None:
    """Reject on the equity curve before fills are fetched; None without a readable curve."""

    if not equity.is_ok:
        return None
    if (
        settings.discovery_quality_max_drawdown_pct is not None
        and equity.max_drawdown_pct is not None
        and equity.max_drawdown_pct > settings.discovery_quality_max_drawdown_pct
    ):
        return PrefilterDecision(status="rejected", fail_reason="max_drawdown_too_high")
    if (
        settings.discovery_quality_require_positive_equity_return
        and equity.return_pct is not None
        and equity.return_pct <= Decimal("0")
    ):
        return PrefilterDecision(status="rejected", fail_reason="equity_return_not_positive")
    return None


def update_candidate_backfill_state(
    candidate: DiscoveryWalletCandidate,
    *,
    metrics: CandidateTradeMetrics,
    fetched: int,
    inserted: int,
    duplicate: int,
    decision: PrefilterDecision,
    backfilled_at: datetime | None = None,
) -> None:
    candidate.status = decision.status
    candidate.fail_reason = decision.fail_reason
    candidate.backfill_status = "succeeded"
    candidate.backfill_error = None
    # The end of the fetched fill window, so a promoted wallet's pool import resumes there.
    candidate.last_backfilled_at = backfilled_at or datetime.now(UTC)
    candidate.backfill_fetched_count = fetched
    candidate.backfill_inserted_count = inserted
    candidate.backfill_duplicate_count = duplicate
    candidate.fill_count = metrics.fill_count
    candidate.closed_trade_count = metrics.closed_trade_count
    candidate.open_trade_count = metrics.open_trade_count
    candidate.ignored_fill_count = metrics.ignored_fill_count
    candidate.net_pnl_usd = metrics.net_pnl_usd
    candidate.profit_factor = metrics.profit_factor
    candidate.win_rate = metrics.win_rate
    candidate.max_drawdown_pct = metrics.max_drawdown_pct
    candidate.average_trade_notional_usd = metrics.average_trade_notional_usd
    candidate.last_trade_time_ms = metrics.last_trade_time_ms
    candidate.updated_at = datetime.now(UTC)


async def mark_candidate_backfill_failed(
    session: AsyncSession,
    *,
    candidate_id: UUID,
    error: str,
) -> None:
    now = datetime.now(UTC)
    await session.execute(
        update(DiscoveryWalletCandidate)
        .where(DiscoveryWalletCandidate.id == candidate_id)
        .values(
            backfill_status="failed",
            backfill_error=error,
            last_backfilled_at=now,
            updated_at=now,
        )
    )
    await session.commit()


def backfill_error_item_from_candidate(
    candidate: DiscoveryWalletCandidate,
):
    wallet_address = candidate.wallet_address
    source = candidate.source
    status = candidate.status
    fail_reason = candidate.fail_reason
    fill_count = candidate.fill_count
    closed_trade_count = candidate.closed_trade_count
    open_trade_count = candidate.open_trade_count
    ignored_fill_count = candidate.ignored_fill_count
    net_pnl_usd = candidate.net_pnl_usd
    profit_factor = candidate.profit_factor
    win_rate = candidate.win_rate
    max_drawdown_pct = candidate.max_drawdown_pct

    def build(*, error: str) -> DiscoveryBackfillItem:
        return DiscoveryBackfillItem(
            wallet_address=wallet_address,
            source=source,
            status=status,
            fail_reason=fail_reason,
            pool_action=None,
            fetched=0,
            inserted=0,
            duplicate=0,
            fill_count=fill_count,
            closed_trade_count=closed_trade_count,
            open_trade_count=open_trade_count,
            ignored_fill_count=ignored_fill_count,
            net_pnl_usd=net_pnl_usd,
            profit_factor=profit_factor,
            win_rate=win_rate,
            max_drawdown_pct=max_drawdown_pct,
            error=error,
        )

    return build


def short_wallet_address(address: str) -> str:
    if len(address) <= 14:
        return address
    return f"{address[:8]}...{address[-6:]}"


def backfill_item_from_candidate(
    candidate: DiscoveryWalletCandidate,
    *,
    fetched: int = 0,
    inserted: int = 0,
    duplicate: int = 0,
    pool_action: str | None = None,
    error: str | None = None,
) -> DiscoveryBackfillItem:
    return DiscoveryBackfillItem(
        wallet_address=candidate.wallet_address,
        source=candidate.source,
        status=candidate.status,
        fail_reason=candidate.fail_reason,
        pool_action=pool_action,
        fetched=fetched,
        inserted=inserted,
        duplicate=duplicate,
        fill_count=candidate.fill_count,
        closed_trade_count=candidate.closed_trade_count,
        open_trade_count=candidate.open_trade_count,
        ignored_fill_count=candidate.ignored_fill_count,
        net_pnl_usd=candidate.net_pnl_usd,
        profit_factor=candidate.profit_factor,
        win_rate=candidate.win_rate,
        max_drawdown_pct=candidate.max_drawdown_pct,
        error=error,
    )


def evaluate_candidate_trade_quality(
    metrics: CandidateTradeMetrics,
    *,
    settings: Settings,
) -> PrefilterDecision:
    if metrics.fill_count <= 0:
        return PrefilterDecision(status="rejected", fail_reason="no_perp_fills")
    if metrics.fill_count < settings.discovery_quality_min_fills:
        return PrefilterDecision(status="rejected", fail_reason="too_few_fills")
    if metrics.closed_trade_count < settings.discovery_quality_min_closed_trades:
        return PrefilterDecision(status="rejected", fail_reason="too_few_closed_trades")
    if settings.discovery_quality_require_positive_net_pnl and metrics.net_pnl_usd <= Decimal("0"):
        return PrefilterDecision(status="rejected", fail_reason="net_pnl_not_positive")
    if settings.discovery_quality_min_profit_factor is not None and (
        metrics.profit_factor is None
        or metrics.profit_factor < settings.discovery_quality_min_profit_factor
    ):
        return PrefilterDecision(status="rejected", fail_reason="profit_factor_below_min")
    if settings.discovery_quality_min_win_rate is not None and (
        metrics.win_rate is None or metrics.win_rate < settings.discovery_quality_min_win_rate
    ):
        return PrefilterDecision(status="rejected", fail_reason="win_rate_below_min")
    if (
        settings.discovery_quality_max_drawdown_pct is not None
        and metrics.max_drawdown_pct is not None
        and metrics.max_drawdown_pct > settings.discovery_quality_max_drawdown_pct
    ):
        return PrefilterDecision(status="rejected", fail_reason="max_drawdown_too_high")

    if (
        settings.discovery_quality_min_average_trade_notional_usd is not None
        and metrics.average_trade_notional_usd
        < settings.discovery_quality_min_average_trade_notional_usd
    ):
        return PrefilterDecision(status="rejected", fail_reason="avg_trade_notional_too_small")
    if (
        settings.discovery_quality_max_average_trade_notional_usd is not None
        and metrics.average_trade_notional_usd
        > settings.discovery_quality_max_average_trade_notional_usd
    ):
        return PrefilterDecision(status="rejected", fail_reason="avg_trade_notional_too_large")
    # Either cap keeps the score below the copy minimum, so the wallet would only
    # take up the pool until low-score pruning archives it.
    if small_copy_score_cap(metrics.copy_size_ratio, settings=settings) is not None:
        return PrefilterDecision(status="rejected", fail_reason="copy_size_too_small")
    if (
        cost_coverage_score_cap(
            metrics.cost_coverage_ratio,
            copy_source=False,
            settings=settings,
        )
        is not None
    ):
        return PrefilterDecision(status="rejected", fail_reason="copy_cost_not_covered")
    return PrefilterDecision(status="accepted")


def calculate_profit_factor(
    gross_profit_usd: Decimal,
    gross_loss_usd: Decimal,
) -> Decimal | None:
    if gross_profit_usd <= Decimal("0") and gross_loss_usd <= Decimal("0"):
        return None
    if gross_loss_usd <= Decimal("0"):
        return Decimal("999") if gross_profit_usd > Decimal("0") else None
    return gross_profit_usd / gross_loss_usd


async def prefilter_discovery_candidates(
    session: AsyncSession,
    *,
    settings: Settings,
    source: str | None = None,
    status: str | None = None,
    run_ids: list[UUID] | None = None,
    limit: int = 500,
    commit: bool,
) -> DiscoveryPrefilterResponse:
    if run_ids is not None and not run_ids:
        return DiscoveryPrefilterResponse(
            evaluated=0,
            accepted=0,
            rejected=0,
            unchanged=0,
            reject_reasons={},
            candidates=[],
        )

    filters: list[ColumnElement[bool]] = [
        DiscoveryWalletCandidate.status.not_in(("promoted", "ignored")),
    ]
    if source:
        filters.append(DiscoveryWalletCandidate.source == source)
    if status:
        filters.append(DiscoveryWalletCandidate.status == status)
    else:
        filters.append(DiscoveryWalletCandidate.status.in_(("discovered", "accepted", "rejected")))
    if run_ids is not None:
        filters.append(DiscoveryWalletCandidate.last_import_run_id.in_(run_ids))

    result = await session.execute(
        select(DiscoveryWalletCandidate)
        .where(*filters)
        .order_by(
            DiscoveryWalletCandidate.last_seen_at.desc(),
            DiscoveryWalletCandidate.source.asc(),
            DiscoveryWalletCandidate.source_rank.asc().nulls_last(),
        )
        .limit(limit)
    )
    candidates = list(result.scalars().all())

    accepted = 0
    rejected = 0
    unchanged = 0
    reject_reasons: dict[str, int] = {}

    for candidate in candidates:
        previous_status = candidate.status
        previous_reason = candidate.fail_reason
        decision = evaluate_discovery_candidate(candidate, settings=settings)
        candidate.status = decision.status
        candidate.fail_reason = decision.fail_reason
        candidate.updated_at = datetime.now(UTC)

        if decision.status == "accepted":
            accepted += 1
        elif decision.status == "rejected":
            rejected += 1
            reason = decision.fail_reason or "unknown"
            reject_reasons[reason] = reject_reasons.get(reason, 0) + 1

        if previous_status == decision.status and previous_reason == decision.fail_reason:
            unchanged += 1

    if commit:
        await session.commit()
    else:
        await session.flush()

    return DiscoveryPrefilterResponse(
        evaluated=len(candidates),
        accepted=accepted,
        rejected=rejected,
        unchanged=unchanged,
        reject_reasons=reject_reasons,
        candidates=candidates,
    )


def evaluate_discovery_candidate(
    candidate: DiscoveryWalletCandidate,
    *,
    settings: Settings,
) -> PrefilterDecision:
    rank_decision = evaluate_optional_max_int(
        candidate.source_rank,
        settings.discovery_prefilter_max_source_rank,
        missing_reason="missing_source_rank",
        high_reason="source_rank_too_low",
        accept_if_missing=settings.discovery_prefilter_accept_if_metrics_missing,
    )
    if rank_decision is not None:
        return rank_decision

    pnl_decision = evaluate_source_pnl(candidate.source_pnl, settings=settings)
    if pnl_decision is not None:
        return pnl_decision

    roi_decision = evaluate_optional_min_decimal(
        candidate.source_roi,
        settings.discovery_prefilter_min_source_roi,
        missing_reason="missing_source_roi",
        low_reason="source_roi_below_min",
        accept_if_missing=settings.discovery_prefilter_accept_if_metrics_missing,
    )
    if roi_decision is not None:
        return roi_decision

    account_value_decision = evaluate_account_value(candidate.account_value, settings=settings)
    if account_value_decision is not None:
        return account_value_decision

    copy_score_decision = evaluate_optional_min_decimal(
        candidate.source_copy_score,
        settings.discovery_prefilter_min_copy_score,
        missing_reason="missing_copy_score",
        low_reason="copy_score_below_min",
        accept_if_missing=settings.discovery_prefilter_accept_if_metrics_missing,
    )
    if copy_score_decision is not None:
        return copy_score_decision

    return PrefilterDecision(status="accepted")


def evaluate_account_value(
    value: Decimal | None, *, settings: Settings
) -> PrefilterDecision | None:
    return evaluate_optional_min_decimal(
        value,
        settings.discovery_prefilter_min_account_value_usd,
        missing_reason="missing_account_value",
        low_reason="account_value_too_small",
        accept_if_missing=settings.discovery_prefilter_accept_if_metrics_missing,
    ) or evaluate_optional_max_decimal(
        value,
        settings.discovery_prefilter_max_account_value_usd,
        missing_reason="missing_account_value",
        high_reason="account_value_too_large",
        accept_if_missing=settings.discovery_prefilter_accept_if_metrics_missing,
    )


def evaluate_source_pnl(value: Decimal | None, *, settings: Settings) -> PrefilterDecision | None:
    if value is None:
        if settings.discovery_prefilter_reject_missing_source_pnl:
            return PrefilterDecision(status="rejected", fail_reason="missing_source_pnl")
        if not settings.discovery_prefilter_accept_if_metrics_missing and (
            settings.discovery_prefilter_require_positive_source_pnl
            or settings.discovery_prefilter_min_source_pnl_usd is not None
        ):
            return PrefilterDecision(status="rejected", fail_reason="missing_source_pnl")
        return None

    if settings.discovery_prefilter_require_positive_source_pnl and value <= Decimal("0"):
        return PrefilterDecision(status="rejected", fail_reason="source_pnl_not_positive")
    if (
        settings.discovery_prefilter_min_source_pnl_usd is not None
        and value < settings.discovery_prefilter_min_source_pnl_usd
    ):
        return PrefilterDecision(status="rejected", fail_reason="source_pnl_below_min")
    return None


def evaluate_optional_min_decimal(
    value: Decimal | None,
    minimum: Decimal | None,
    *,
    missing_reason: str,
    low_reason: str,
    accept_if_missing: bool,
) -> PrefilterDecision | None:
    if minimum is None:
        return None
    if value is None:
        if accept_if_missing:
            return None
        return PrefilterDecision(status="rejected", fail_reason=missing_reason)
    if value < minimum:
        return PrefilterDecision(status="rejected", fail_reason=low_reason)
    return None


def evaluate_optional_max_decimal(
    value: Decimal | None,
    maximum: Decimal | None,
    *,
    missing_reason: str,
    high_reason: str,
    accept_if_missing: bool,
) -> PrefilterDecision | None:
    if maximum is None:
        return None
    if value is None:
        if accept_if_missing:
            return None
        return PrefilterDecision(status="rejected", fail_reason=missing_reason)
    if value > maximum:
        return PrefilterDecision(status="rejected", fail_reason=high_reason)
    return None


def evaluate_optional_max_int(
    value: int | None,
    maximum: int | None,
    *,
    missing_reason: str,
    high_reason: str,
    accept_if_missing: bool,
) -> PrefilterDecision | None:
    if maximum is None:
        return None
    if value is None:
        if accept_if_missing:
            return None
        return PrefilterDecision(status="rejected", fail_reason=missing_reason)
    if value > maximum:
        return PrefilterDecision(status="rejected", fail_reason=high_reason)
    return None


def normalize_requested_sources(sources: list[str]) -> list[str]:
    normalized = []
    for source in sources:
        source_key = source.strip()
        if not source_key:
            continue
        if source_key not in KNOWN_DISCOVERY_SOURCES:
            raise UnknownDiscoverySourceError(f"Unknown discovery source: {source_key}")
        if source_key not in normalized:
            normalized.append(source_key)
    if not normalized:
        raise UnknownDiscoverySourceError("At least one discovery source is required.")
    return normalized


def discovery_candidate_record(candidate: DiscoveryCandidate, *, run_id: UUID) -> dict[str, Any]:
    return {
        "wallet_address": candidate.wallet_address,
        "source": candidate.source,
        "source_rank": candidate.source_rank,
        "source_label": candidate.source_label,
        "source_cohort": candidate.source_cohort,
        "source_account_value_usd": candidate.account_value,
        "source_pnl_usd": candidate.source_pnl,
        "source_roi_pct": candidate.source_roi,
        "source_copy_score": candidate.source_copy_score,
        "account_role": candidate.account_role,
        "parent_address": candidate.parent_address,
        "subaccount_name": candidate.subaccount_name,
        "status": "discovered",
        "fail_reason": None,
        "last_import_run_id": run_id,
        "raw_payload": candidate.raw_payload,
    }


def compact_leaderboard_payload(row: dict[str, Any], *, window: str) -> dict[str, Any]:
    return {
        "ethAddress": row.get("ethAddress"),
        "displayName": row.get("displayName"),
        "accountValue": row.get("accountValue"),
        "window": window,
        "windowPerformance": get_window(row, window),
        "monthPerformance": get_window(row, "month"),
        "allTimePerformance": get_window(row, "allTime"),
    }


def vault_sort_value(row: dict[str, Any], *, window: str) -> tuple[Decimal, Decimal]:
    return (
        vault_roi(row, window=window) or Decimal("-1000000000000"),
        vault_tvl(row) or Decimal("0"),
    )


def vault_tvl(row: dict[str, Any]) -> Decimal | None:
    summary = row.get("summary")
    if not isinstance(summary, dict):
        return None
    return decimal_or_none(summary.get("tvl"))


def vault_roi(row: dict[str, Any], *, window: str) -> Decimal | None:
    return estimate_roi_percent(vault_pnl(row, window=window), vault_tvl(row))


def vault_tvl_below_minimum(tvl: Decimal, *, settings: Settings) -> bool:
    minimum = settings.discovery_prefilter_min_account_value_usd
    return minimum is not None and tvl < minimum


def vault_pnl(row: dict[str, Any], *, window: str) -> Decimal | None:
    pnls = row.get("pnls")
    if not isinstance(pnls, list):
        return None
    for item in pnls:
        if (
            isinstance(item, list)
            and len(item) == 2
            and item[0] == window
            and isinstance(item[1], list)
        ):
            return latest_decimal(item[1])
    return None


def latest_decimal(values: list[Any]) -> Decimal | None:
    for value in reversed(values):
        parsed = decimal_or_none(value)
        if parsed is not None:
            return parsed
    return None


def decimal_string(value: Decimal | None) -> str:
    return "" if value is None else str(value)


def compact_vault_payload(row: dict[str, Any], *, rank: int, window: str) -> dict[str, Any]:
    summary = dict_field(row, "summary")
    return {
        "name": summary.get("name"),
        "vaultAddress": summary.get("vaultAddress"),
        "leader": summary.get("leader"),
        "tvl": summary.get("tvl"),
        "isClosed": summary.get("isClosed"),
        "relationship": summary.get("relationship"),
        "createTimeMillis": summary.get("createTimeMillis"),
        "apr": row.get("apr"),
        "dayPnl": decimal_string(vault_pnl(row, window="day")),
        "weekPnl": decimal_string(vault_pnl(row, window="week")),
        "monthPnl": decimal_string(vault_pnl(row, window="month")),
        "allTimePnl": decimal_string(vault_pnl(row, window="allTime")),
        "window": window,
        "windowPnl": decimal_string(vault_pnl(row, window=window)),
        "windowRoi": decimal_string(vault_roi(row, window=window)),
        "monthRoi": decimal_string(vault_roi(row, window="month")),
        "sortMetric": f"{window}_roi_then_tvl",
        "sourceRank": rank,
    }


def vault_source_label(vault_name: str, *, window: str, role: str) -> str:
    if window == "month":
        return f"{vault_name} {role}"
    return f"{vault_name} {leaderboard_window_label(window)} {role}"


def vault_source_cohort(*, window: str, role: str) -> str:
    if window == "month":
        return role
    return f"{leaderboard_window_label(window)} {role}"


def vault_relationship_type(summary: dict[str, Any]) -> str | None:
    relationship = summary.get("relationship")
    if not isinstance(relationship, dict):
        return None
    relationship_type = relationship.get("type")
    return relationship_type if isinstance(relationship_type, str) else None


def extract_hyperdash_rows(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("items", "traders", "wallets", "rows", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = extract_hyperdash_rows(value)
            if nested:
                return nested
    return []


def extract_hypertracker_rows(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("items", "wallets", "rows", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = extract_hypertracker_rows(value)
            if nested:
                return nested
    return []


def should_use_hyperdash_graphql(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host == "api.hyperdash.com" and parsed.path.rstrip("/") == "/graphql":
        return True
    return host in {"hyperdash.com", "www.hyperdash.com"} and parsed.path.startswith("/explore")


def hyperdash_cohort_id_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    try:
        cohorts_index = parts.index("cohorts")
    except ValueError:
        return None
    if cohorts_index + 1 >= len(parts):
        return None
    return parts[cohorts_index + 1]


def hypertracker_static_base_url(settings: Settings) -> str:
    return settings.discovery_hypertracker_static_base_url.strip().rstrip("/")


def hypertracker_segment_wallets_url(source: str, settings: Settings) -> str:
    base_url = hypertracker_static_base_url(settings)
    if not base_url:
        return ""
    segment_id = HYPERTRACKER_SEGMENT_SOURCES[source]
    return f"{base_url}/segment_{segment_id}_wallets.json"


def hypertracker_leaderboard_url(source: str, settings: Settings) -> str:
    base_url = hypertracker_static_base_url(settings)
    if not base_url:
        return ""
    source_config = HYPERTRACKER_LEADERBOARD_SOURCES[source]
    return f"{base_url}/{source_config['file']}"


def extract_path(payload: dict[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = payload
    for part in path:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def dict_field(row: dict[str, Any], key: str) -> dict[str, Any]:
    value = row.get(key)
    return value if isinstance(value, dict) else {}


def first_present(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    return None


def estimate_roi_percent(
    pnl: Decimal | None,
    account_value: Decimal | None,
) -> Decimal | None:
    if pnl is None or account_value is None:
        return None
    denominator = account_value - pnl
    if denominator <= Decimal("0"):
        return None
    return (pnl / denominator) * Decimal("100")


def compact_hyperdash_system_group_payload(
    row: dict[str, Any],
    *,
    group_id: str,
    rank: int,
) -> dict[str, Any]:
    return {
        "address": row.get("address"),
        "label": row.get("label"),
        "displayName": row.get("displayName"),
        "lastTradeAt": row.get("lastTradeAt"),
        "lastFillAt": row.get("lastFillAt"),
        "pnl": row.get("pnl"),
        "perpsEquity": row.get("perpsEquity"),
        "winrate": row.get("winrate"),
        "totalTrades": row.get("totalTrades"),
        "totalWinningTrades": row.get("totalWinningTrades"),
        "totalLosingTrades": row.get("totalLosingTrades"),
        "sharpe": row.get("sharpe"),
        "drawdown": row.get("drawdown"),
        "copyScore": row.get("copyScore"),
        "tag": row.get("tag"),
        "topAssets": row.get("topAssets"),
        "sourceGroupId": group_id,
        "sourceRank": rank,
    }


def compact_hyperdash_cohort_payload(
    row: dict[str, Any],
    *,
    cohort_id: str,
    rank: int,
) -> dict[str, Any]:
    return {
        "address": row.get("address"),
        "accountValue": row.get("accountValue"),
        "perpPnl": row.get("perpPnl"),
        "copyScore": row.get("copyScore"),
        "displayName": row.get("displayName"),
        "tag": row.get("tag"),
        "label": row.get("label"),
        "verified": row.get("verified"),
        "totalNotional": row.get("totalNotional"),
        "longNotional": row.get("longNotional"),
        "shortNotional": row.get("shortNotional"),
        "lastTradeAt": row.get("lastTradeAt"),
        "positions": row.get("positions"),
        "sourceCohortId": cohort_id,
        "sourceRank": rank,
    }


def compact_hypertracker_segment_payload(
    row: dict[str, Any],
    *,
    segment_id: int,
    segment_slug: str,
    rank: int,
) -> dict[str, Any]:
    vault = row.get("vault") if isinstance(row.get("vault"), dict) else None
    closest_liq = row.get("closestLiq") if isinstance(row.get("closestLiq"), dict) else None
    return {
        "address": row.get("address"),
        "displayName": row.get("displayName"),
        "verified": row.get("verified"),
        "segments": row.get("segments"),
        "favoriteCount": row.get("favoriteCount"),
        "totalEquity": row.get("totalEquity"),
        "perpEquity": row.get("perpEquity"),
        "perpPnl": row.get("perpPnl"),
        "exposureRatio": row.get("exposureRatio"),
        "perpBias": row.get("perpBias"),
        "openValue": row.get("openValue"),
        "sumUpnl": row.get("sumUpnl"),
        "earliestActivityAt": row.get("earliestActivityAt"),
        "vaultLeader": vault.get("leader") if vault else None,
        "vaultName": vault.get("name") if vault else None,
        "closestLiquidationCoin": closest_liq.get("coin") if closest_liq else None,
        "closestLiquidationProgress": closest_liq.get("progress") if closest_liq else None,
        "sourceSegmentId": segment_id,
        "sourceSegmentSlug": segment_slug,
        "sourceRank": rank,
    }


def compact_hypertracker_leaderboard_payload(
    row: dict[str, Any],
    *,
    leaderboard_slug: str,
    rank: int,
) -> dict[str, Any]:
    profile = dict_field(row, "profile")
    vault = profile.get("vault") if isinstance(profile.get("vault"), dict) else None
    return {
        "address": row.get("address"),
        "age": row.get("age"),
        "avgPnl": row.get("avgPnl"),
        "greenDays": row.get("greenDays"),
        "volume": row.get("volume"),
        "highestPnl": row.get("highestPnl"),
        "perpEquity": row.get("perpEquity"),
        "exposureRatio": row.get("exposureRatio"),
        "bias": row.get("bias"),
        "profileDisplayName": profile.get("displayName"),
        "profileVerified": profile.get("verified"),
        "profileSegments": profile.get("segments"),
        "profileFavoriteCount": profile.get("favoriteCount"),
        "profileTotalEquity": profile.get("totalEquity"),
        "profilePerpEquity": profile.get("perpEquity"),
        "profilePerpPnl": profile.get("perpPnl"),
        "profileEarliestActivityAt": profile.get("earliestActivityAt"),
        "vaultLeader": vault.get("leader") if vault else None,
        "vaultName": vault.get("name") if vault else None,
        "sourceLeaderboardSlug": leaderboard_slug,
        "sourceRank": rank,
    }


def extract_address(row: dict[str, Any]) -> str | None:
    for key in ("address", "walletAddress", "wallet_address", "ethAddress", "user", "account"):
        value = row.get(key)
        if not isinstance(value, str):
            continue
        address = normalized_address_or_none(value)
        if address is not None:
            return address
    return None


def normalized_address_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalize_wallet_address(value)
    except ValueError:
        return None


def hyperdash_url_for_source(source: str, settings: Settings) -> str | None:
    setting_name = HYPERDASH_URL_SETTINGS.get(source)
    if not setting_name:
        return None
    value = getattr(settings, setting_name)
    return value if isinstance(value, str) and value.strip() else None


def decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.strip().replace("%", "").replace(",", "")
    try:
        return Decimal(str(value))
    except InvalidOperation, TypeError, ValueError:
        return None


def int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def window_label(window: str) -> str:
    labels = {
        "day": "1D",
        "week": "7D",
        "month": "30D",
        "allTime": "all-time",
    }
    return labels.get(window, window)
