import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from uuid import uuid4

from sqlalchemy import case, desc, func, select

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.models import PaperPosition, TradingAccount, TradingPosition, WalletScore, WatchedWallet
from app.db.session import get_sessionmaker
from app.integrations.hyperliquid_client import HyperliquidClient
from app.integrations.hyperliquid_info_budget import (
    close_shared_info_budget,
    configure_shared_info_budget,
    info_priority,
    info_usage_snapshot,
)
from app.integrations.hyperliquid_live_client import HyperliquidLiveTradingClient
from app.integrations.hyperliquid_ws_client import (
    HyperliquidWebSocketError,
    UserFillsSubscriptions,
    stream_all_mids,
    stream_user_fills,
)
from app.integrations.redis_client import close_redis_clients, get_redis
from app.services.copy_execution_cache import (
    AllocationSnapshotCache,
    LiveCopyLaneSyncTracker,
)
from app.services.copy_policy import record_copy_policy
from app.services.copy_signal_service import (
    SourceStateCache,
    fill_read_priority,
    source_fill_from_wallet_fill,
    warm_source_state_cache,
)
from app.services.copy_types import CopyAllocationCache, CopyBatchResult
from app.services.discovery_service import load_discovery_start_plan, run_discovery_import
from app.services.exit_watch_service import (
    ExitFillCatchUp,
    ExitTrigger,
    ExitWatchPass,
    ExitWatchState,
    exit_fills_missing,
    exit_watch_interval_seconds,
    load_exit_watch_markets,
    watch_source_exits,
)
from app.services.fill_catch_up_service import (
    catch_up_fills_after_snapshot,
    catch_up_fills_since_last_poll,
)
from app.services.fill_import_service import FillImportStorageLimitError
from app.services.job_lock_service import JobLockAlreadyHeldError, job_lock
from app.services.live_close_service import enforce_live_hard_stop, resume_live_close_all_operations
from app.services.live_copy_service import (
    bootstrap_missing_live_source_attribution,
    live_copy_processing_enabled,
    load_live_accounts_for_source_copy,
    process_live_copy_fills,
    process_live_copy_recovery,
    synchronize_live_copy_lanes,
)
from app.services.live_copy_state_service import (
    LIVE_COPY_ORIGIN_PERIODIC_RECOVERY,
    LIVE_COPY_ORIGIN_SNAPSHOT_RECOVERY,
    LIVE_COPY_ORIGIN_STARTUP_RECOVERY,
    LiveCopyProcessingDeferred,
    LiveCopyProcessingOrigin,
)
from app.services.live_copy_work_service import (
    claim_next_live_copy_work,
    complete_live_copy_work,
    load_claimed_live_copy_wallet_fill,
    retry_live_copy_work,
)
from app.services.live_order_submission import recover_live_order_dispatches
from app.services.live_performance_service import refresh_live_daily_loss_pause
from app.services.live_reconciliation_service import (
    LiveReconciliationResult,
    reconcile_live_trading_account,
)
from app.services.live_trading_constants import LIVE_EXCHANGE_SOURCE
from app.services.live_trading_errors import LiveReconciliationError, LiveTradingServiceError
from app.services.market_price_cache import MarketPriceCache, dex_from_coin
from app.services.operation_status_service import (
    OperationCanceledError,
    mark_operation_failed,
    mark_operation_started,
    mark_operation_succeeded,
)
from app.services.paper_funding_observer import run_funding_observer
from app.services.paper_risk_service import PaperRiskLoopState, run_paper_risk_once
from app.services.paper_trading_service import (
    process_paper_copy_fills,
    process_paper_copy_recovery,
    record_wallet_monitoring_snapshot,
    refresh_copy_allocations,
    run_paper_hard_stops,
    run_paper_retained_source_time_limits,
    store_copy_allocations,
)
from app.services.pool_fill_import_service import import_due_pool_wallet_fills
from app.services.realtime_event_service import publish_event as publish_realtime_event
from app.services.realtime_execution_inbox_service import (
    ClaimedRealtimeExecution,
    claim_next_realtime_execution,
    complete_realtime_execution,
    renew_realtime_execution,
    retry_realtime_execution,
)
from app.services.realtime_fill_service import StoredRealtimeFills, store_realtime_fills
from app.services.realtime_subscription_state_service import (
    mark_exit_watch_state,
    mark_realtime_subscription_state,
)
from app.services.wallet_cleanup_service import prune_all_wallets
from app.services.wallet_score_service import recalculate_wallet_scores
from app.services.worker_heartbeat_service import delete_worker_heartbeat, mark_worker_heartbeat
from app.services.worker_lease_service import (
    WorkerCapabilityLeaseUnavailableError,
    worker_capability_leases,
)
from app.services.worker_runtime import WorkerRuntimeState, run_supervised_worker_loop

logger = logging.getLogger(__name__)
TRADING_WORKER_ROLES = {"all", "trading"}
MAINTENANCE_WORKER_ROLES = {"all", "maintenance"}
RUNTIME_EVENT_TIMEOUT_SECONDS = 2
RUNTIME_EVENT_BATCH_CONCURRENCY = 16
RUNTIME_EVENT_BATCH_TIMEOUT_SECONDS = RUNTIME_EVENT_TIMEOUT_SECONDS + 0.5
DURABLE_QUEUE_POLL_FALLBACK_SECONDS = 5
REALTIME_EXECUTION_CONCURRENCY = 2


@dataclass(frozen=True)
class RealtimeExecutionWorkItem:
    inbox_id: str


@dataclass(frozen=True)
class LiveCopyWorkWakeItem:
    wallet_address: str


class RealtimeExecutionProcessingError(RuntimeError):
    pass


@dataclass(frozen=True)
class CopyExecutionResources:
    """Clients and caches shared by the copy execution loops of one trading worker."""

    info_client: HyperliquidClient
    trading_client: HyperliquidLiveTradingClient | None
    allocation_cache: CopyAllocationCache
    source_state_cache: SourceStateCache | None
    lane_sync_tracker: LiveCopyLaneSyncTracker


class CopyRecoveryRequests:
    """Sources a copy recovery loop replays right away instead of at its next pass.

    The exit watcher requests a source after it fetched the fills of an exit, so
    the copies follow within seconds. A request that meets another recovery
    holding the job lock is kept and tried again shortly.
    """

    def __init__(
        self,
        *,
        retry_seconds: float = 1.0,
        capacity: int | None = None,
    ) -> None:
        self.retry_seconds = retry_seconds
        self.capacity = capacity
        self._due: dict[str, tuple[float, int]] = {}
        self._requested = asyncio.Event()

    def request(self, source_wallets: Iterable[str]) -> None:
        now = monotonic()
        for source in source_wallets:
            if source:
                self._enqueue(source.lower(), now, 0)

    def _enqueue(self, source: str, due: float, attempt: int) -> None:
        current = self._due.get(source)
        if current is not None and current[0] <= due:
            return
        if current is None and self.capacity is not None and len(self._due) >= self.capacity:
            logger.warning("Paper exit wake queue full, periodic recovery will pick up overflow")
            return
        self._due[source] = (due, attempt)
        self._requested.set()

    def retry_later(self, source: str, attempt: int, *, busy: bool) -> None:
        if not busy and attempt >= 3:
            return
        delay = self.retry_seconds * (1 if busy else 2**attempt)
        self._enqueue(source, monotonic() + delay, attempt if busy else attempt + 1)

    def take(self) -> dict[str, tuple[float, int]]:
        """Take only due work, in deadline order. Leave time for the full sweep."""
        self._requested.clear()
        now = monotonic()
        ready = sorted((due, key) for key, (due, _) in self._due.items() if due <= now)
        if self.capacity is not None:
            ready = ready[:8]
        return {key: self._due.pop(key) for _, key in ready}

    async def wait(self, stop_event: asyncio.Event, timeout: float) -> None:
        """Wait for a request, the stop, or the timeout; a kept retry shortens it."""

        self._requested.clear()
        if self._due:
            timeout = min(timeout, min(self._due.values())[0] - monotonic())
        if timeout <= 0:
            return
        waiters = (
            asyncio.ensure_future(self._requested.wait()),
            asyncio.ensure_future(stop_event.wait()),
        )
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)


def build_copy_execution_resources(settings: Any) -> CopyExecutionResources:
    source_state_max_age = settings.trading_copy_source_state_cache_max_age_seconds
    return CopyExecutionResources(
        info_client=HyperliquidClient(settings, priority="execution").open(),
        trading_client=(
            HyperliquidLiveTradingClient(settings=settings)
            if live_copy_processing_enabled(settings)
            else None
        ),
        # The realtime loop refreshes allocations every subscription refresh,
        # so a snapshot older than two refreshes means that loop is stalled.
        allocation_cache=AllocationSnapshotCache(
            max_age_seconds=2 * settings.realtime_subscription_refresh_seconds
        ),
        source_state_cache=(
            SourceStateCache(max_age_seconds=source_state_max_age)
            if source_state_max_age > 0
            else None
        ),
        lane_sync_tracker=LiveCopyLaneSyncTracker(),
    )


def copy_processing_enabled(settings: Any) -> bool:
    return bool(
        (settings.paper_trading_enabled and settings.paper_copy_enabled)
        or live_copy_processing_enabled(settings)
    )


async def publish_event(
    redis: Any,
    *,
    event_type: str,
    channel: str,
    message: str,
    payload: dict[str, Any],
    producer: str = "monitor_worker",
    severity: str = "info",
    correlation_id: str | None = None,
    dedupe_key: str | None = None,
) -> dict[str, Any] | None:
    """Publish a presentation event without affecting worker correctness."""
    try:
        return await asyncio.wait_for(
            publish_realtime_event(
                redis,
                event_type=event_type,
                channel=channel,
                message=message,
                payload=payload,
                producer=producer,
                severity=severity,
                correlation_id=correlation_id,
                dedupe_key=dedupe_key,
            ),
            timeout=RUNTIME_EVENT_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.warning(
            "runtime event publication failed type=%s channel=%s",
            event_type,
            channel,
            exc_info=True,
        )
        return None


async def publish_event_batch(redis: Any, events: list[dict[str, Any]]) -> None:
    if not events:
        return
    semaphore = asyncio.Semaphore(RUNTIME_EVENT_BATCH_CONCURRENCY)

    async def publish_one(event: dict[str, Any]) -> None:
        async with semaphore:
            await publish_event(redis, **event)

    tasks = [
        asyncio.create_task(publish_one(event), name="runtime-event-publication")
        for event in events
    ]
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks),
            timeout=RUNTIME_EVENT_BATCH_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "runtime event batch publication timed out events=%s timeout_seconds=%s",
            len(events),
            RUNTIME_EVENT_BATCH_TIMEOUT_SECONDS,
        )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_worker() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    stop_event = asyncio.Event()

    def request_stop() -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except NotImplementedError:
            pass

    logger.info(
        "monitor worker started env=%s mode=%s role=%s live_trading=%s",
        settings.app_env,
        settings.system_mode,
        settings.worker_role,
        settings.live_trading_enabled,
    )
    sessionmaker = get_sessionmaker(settings)
    redis = get_redis(settings.redis_url)
    configure_shared_info_budget(settings)
    try:
        if sessionmaker is None:
            logger.error(
                "monitor worker cannot start realtime subscriptions: database is not configured"
            )
            return

        await run_monitor_services_with_lease_retry(
            sessionmaker=sessionmaker,
            redis=redis,
            stop_event=stop_event,
            settings=settings,
        )
    finally:
        await close_shared_info_budget()
        await close_redis_clients()
        logger.info("monitor worker stopped")


async def run_monitor_services_with_lease_retry(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
) -> None:
    while not stop_event.is_set():
        try:
            await run_monitor_services(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
            )
            return
        except WorkerCapabilityLeaseUnavailableError as exc:
            retry_seconds = getattr(settings, "worker_loop_restart_delay_seconds", 5)
            logger.info(
                "worker capability lease is still owned; retrying in %s seconds: %s",
                retry_seconds,
                exc,
            )
            await sleep_until_stop(stop_event, retry_seconds)


async def run_monitor_services(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
) -> None:
    capabilities = worker_capabilities(settings)
    runtime = WorkerRuntimeState(
        role=settings.worker_role,
        capabilities=capabilities,
        realtime_queue_capacity=getattr(settings, "realtime_execution_queue_size", 1000),
    )
    async with worker_capability_leases(
        sessionmaker,
        capabilities=capabilities,
        ttl_seconds=getattr(settings, "worker_capability_lease_ttl_seconds", 90),
        runtime_stop_event=stop_event,
    ):
        await run_owned_monitor_services(
            sessionmaker=sessionmaker,
            redis=redis,
            stop_event=stop_event,
            settings=settings,
            runtime=runtime,
        )


async def run_owned_monitor_services(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    runtime: WorkerRuntimeState,
) -> None:
    copy_resources = (
        build_copy_execution_resources(settings)
        if worker_runs_trading(settings) and copy_processing_enabled(settings)
        else None
    )
    try:
        await run_monitor_loops(
            sessionmaker=sessionmaker,
            redis=redis,
            stop_event=stop_event,
            settings=settings,
            runtime=runtime,
            copy_resources=copy_resources,
        )
    finally:
        if copy_resources is not None:
            await copy_resources.info_client.aclose()


async def run_monitor_loops(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    runtime: WorkerRuntimeState,
    copy_resources: CopyExecutionResources | None,
) -> None:
    runs_trading = worker_runs_trading(settings)
    runs_maintenance = worker_runs_maintenance(settings)
    await publish_event(
        redis,
        event_type="system",
        channel="events:system",
        message=f"Monitor worker started with role {settings.worker_role}.",
        payload={
            "workerRole": settings.worker_role,
            "tradingLoops": runs_trading,
            "maintenanceLoops": runs_maintenance,
            "network": settings.hyperliquid_network,
            "maxRealtimeWallets": settings.max_realtime_wallets,
        },
    )
    service_started_at = datetime.now(UTC)
    tasks: list[asyncio.Task[None]] = []

    async def publish_loop_error(name: str, error: BaseException) -> None:
        logger.error("worker loop failed and will restart loop=%s", name, exc_info=error)
        await publish_event(
            redis,
            event_type="worker_loop_error",
            channel="events:system",
            message=f"Worker loop {name} failed and will restart.",
            payload={"loop": name, "error": str(error)},
            severity="error",
        )

    def add_supervised(name: str, loop_factory: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(
            run_supervised_worker_loop(
                name=name,
                loop_factory=loop_factory,
                stop_event=stop_event,
                runtime=runtime,
                restart_delay_seconds=getattr(
                    settings,
                    "worker_loop_restart_delay_seconds",
                    5,
                ),
                on_error=publish_loop_error,
            ),
            name=f"worker-loop:{name}",
        )
        tasks.append(task)
        return task

    price_cache = (
        MarketPriceCache()
        if runs_trading
        and (
            (settings.paper_trading_enabled and settings.paper_copy_enabled)
            or live_copy_processing_enabled(settings)
        )
        and settings.trading_copy_use_live_mid_price
        and settings.trading_copy_market_price_cache_enabled
        else None
    )
    if price_cache is not None:
        await price_cache.request_dexes(settings.trading_copy_market_price_cache_dexes)
        add_supervised(
            "market-price-cache",
            lambda: run_market_price_cache_loop(
                price_cache=price_cache,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
            ),
        )
    if runs_trading and copy_processing_enabled(settings):
        tasks.append(
            asyncio.create_task(
                run_startup_copy_recovery_once(
                    runtime=runtime,
                    sessionmaker=sessionmaker,
                    redis=redis,
                    settings=settings,
                    price_cache=price_cache,
                ),
                name="worker-once:startup-copy-recovery",
            )
        )

    add_supervised(
        "heartbeat",
        lambda: run_worker_heartbeat_loop(
            sessionmaker=sessionmaker,
            stop_event=stop_event,
            settings=settings,
            service_started_at=service_started_at,
            trading_loops=runs_trading,
            maintenance_loops=runs_maintenance,
            runtime=runtime,
        ),
    )
    if runs_maintenance and settings.discovery_enabled:
        add_supervised(
            "discovery-import",
            lambda: run_discovery_import_loop(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
                interval_seconds=settings.discovery_import_interval_seconds,
                run_on_start=settings.discovery_import_on_worker_start,
            ),
        )

    if runs_maintenance and settings.pool_fill_import_enabled:
        add_supervised(
            "pool-fill-import",
            lambda: run_pool_fill_import_loop(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
                price_cache=price_cache,
            ),
        )

    if runs_maintenance and settings.scoring_enabled and not settings.pool_fill_import_enabled:
        add_supervised(
            "wallet-scoring",
            lambda: run_scoring_loop(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
            ),
        )

    paper_recovery_requests = CopyRecoveryRequests(capacity=256)
    live_recovery_requests = CopyRecoveryRequests()
    if runs_trading and settings.paper_trading_enabled and settings.paper_copy_enabled:
        if settings.paper_copy_funding_enabled:
            add_supervised(
                "paper-funding-observer",
                lambda: run_funding_observer(sessionmaker, stop_event, settings),
            )
        add_supervised(
            "paper-risk",
            lambda: run_paper_risk_loop(
                sessionmaker=sessionmaker,
                stop_event=stop_event,
                settings=settings,
                price_cache=price_cache,
            ),
        )
        add_supervised(
            "paper-copy-recovery",
            lambda: run_paper_copy_recovery_loop(
                runtime=runtime,
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
                price_cache=price_cache,
                recovery_requests=paper_recovery_requests,
            ),
        )

    if runs_trading and live_copy_processing_enabled(settings):
        add_supervised(
            "live-copy-recovery",
            lambda: run_live_copy_recovery_loop(
                runtime=runtime,
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
                price_cache=price_cache,
                recovery_requests=live_recovery_requests,
            ),
        )

    if runs_trading and copy_resources is not None and settings.trading_copy_exit_watch_seconds > 0:
        exit_watch_requests = [
            *(
                [paper_recovery_requests]
                if settings.paper_trading_enabled and settings.paper_copy_enabled
                else []
            ),
            *([live_recovery_requests] if live_copy_processing_enabled(settings) else []),
        ]
        add_supervised(
            "copy-exit-watch",
            lambda: run_copy_exit_watch_loop(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
                copy_resources=copy_resources,
                runtime=runtime,
                recovery_requests=exit_watch_requests,
            ),
        )

    if copy_resources is not None and copy_resources.source_state_cache is not None:
        add_supervised(
            "source-state-warmup",
            lambda: run_source_state_warmup_loop(
                copy_resources=copy_resources,
                stop_event=stop_event,
                settings=settings,
            ),
        )

    if (
        runs_trading
        and settings.live_trading_enabled
        and settings.live_trading_reconciliation_enabled
    ):
        add_supervised(
            "live-reconciliation",
            lambda: run_live_trading_reconciliation_loop(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
            ),
        )

    realtime_execution_queue: asyncio.Queue[RealtimeExecutionWorkItem] | None = None
    live_copy_work_queue: asyncio.Queue[LiveCopyWorkWakeItem] | None = None
    if runs_trading:
        realtime_intake_closed = asyncio.Event()
        realtime_execution_queue = asyncio.Queue(
            maxsize=getattr(settings, "realtime_execution_queue_size", 1000)
        )
        live_copy_work_queue = asyncio.Queue(
            maxsize=getattr(settings, "realtime_execution_queue_size", 1000)
        )
        runtime.mark_queue_state(
            depth=0,
            capacity=realtime_execution_queue.maxsize,
        )
        add_supervised(
            "realtime-execution",
            lambda: run_realtime_execution_loop(
                execution_queue=realtime_execution_queue,
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                intake_closed_event=realtime_intake_closed,
                settings=settings,
                price_cache=price_cache,
                runtime=runtime,
                copy_resources=copy_resources,
                paper_recovery_requests=paper_recovery_requests,
            ),
        )
        add_supervised(
            "live-copy-work",
            lambda: run_live_copy_work_loop(
                work_queue=live_copy_work_queue,
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                intake_closed_event=realtime_intake_closed,
                settings=settings,
                price_cache=price_cache,
                runtime=runtime,
                copy_resources=copy_resources,
            ),
        )
        realtime_subscription_task = add_supervised(
            "realtime-subscription",
            lambda: run_realtime_monitor_loop(
                sessionmaker=sessionmaker,
                redis=redis,
                stop_event=stop_event,
                settings=settings,
                price_cache=price_cache,
                execution_queue=realtime_execution_queue,
                live_copy_work_queue=live_copy_work_queue,
                runtime=runtime,
                copy_resources=copy_resources,
            ),
        )
        realtime_subscription_task.add_done_callback(lambda _task: realtime_intake_closed.set())

    if not tasks:
        logger.warning("monitor worker role %s has no enabled loops", settings.worker_role)

    try:
        await stop_event.wait()
    finally:
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=getattr(settings, "worker_shutdown_drain_seconds", 30),
            )
        except TimeoutError:
            logger.warning("worker shutdown drain timed out; canceling remaining loops")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                async with sessionmaker() as session:
                    await delete_worker_heartbeat(
                        session,
                        role=settings.worker_role,
                        instance_id=runtime.instance_id,
                    )
                    await session.commit()
            except Exception:
                logger.exception("failed to remove worker heartbeat during shutdown")


def disconnect_reason(error: HyperliquidWebSocketError) -> str:
    if isinstance(error.__cause__, TimeoutError):
        return "heartbeat_timeout" if "heartbeat" in str(error) else "transport_timeout"
    close = getattr(error.__cause__, "rcvd", None)
    if close and str(close.reason).strip().lower() in {"session expired", "session timeout"}:
        return "session_expired"
    return "stream_error"


async def run_realtime_monitor_loop(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
    execution_queue: asyncio.Queue[RealtimeExecutionWorkItem] | None = None,
    live_copy_work_queue: asyncio.Queue[LiveCopyWorkWakeItem] | None = None,
    runtime: WorkerRuntimeState | None = None,
    copy_resources: CopyExecutionResources | None = None,
) -> None:
    allocation_cache = copy_resources.allocation_cache if copy_resources is not None else None
    while not stop_event.is_set():
        wallet_addresses = await load_realtime_wallets(
            sessionmaker=sessionmaker,
            max_wallets=settings.max_realtime_wallets,
            settings=settings,
            allocation_cache=allocation_cache,
        )
        if not wallet_addresses:
            if runtime is not None:
                runtime.mark_realtime_subscription_idle()
                await persist_realtime_subscription_runtime(
                    sessionmaker=sessionmaker,
                    runtime=runtime,
                    settings=settings,
                )
            logger.info("no enabled wallets available for realtime monitoring")
            await publish_event(
                redis,
                event_type="system",
                channel="events:system",
                message="No enabled wallets available for realtime monitoring.",
                payload={},
            )
            await sleep_until_stop(stop_event, settings.realtime_subscription_refresh_seconds)
            continue

        if runtime is not None:
            runtime.mark_realtime_subscription_connecting(wallet_addresses)
            await persist_realtime_subscription_runtime(
                sessionmaker=sessionmaker,
                runtime=runtime,
                settings=settings,
            )
        logger.info("subscribing to realtime fills wallets=%s", ",".join(wallet_addresses))
        await publish_event(
            redis,
            event_type="system",
            channel="events:system",
            message=f"Subscribed to {len(wallet_addresses)} realtime wallet fills.",
            payload={"walletAddresses": wallet_addresses},
        )

        # One connection follows the slot wallets; a changed set is applied to it
        # with subscribe and unsubscribe messages instead of a reconnect.
        subscriptions = UserFillsSubscriptions(wallet_addresses)

        async def handle_message(
            message: dict[str, Any],
            followed: UserFillsSubscriptions = subscriptions,
        ) -> None:
            await handle_websocket_message(
                message,
                sessionmaker=sessionmaker,
                redis=redis,
                wallet_addresses=followed.wallets,
                settings=settings,
                price_cache=price_cache,
                execution_queue=execution_queue,
                live_copy_work_queue=live_copy_work_queue,
                runtime=runtime,
            )

        async def handle_subscribed(wallet_address: str) -> None:
            if runtime is None:
                return
            if runtime.mark_realtime_subscription_acknowledged(wallet_address):
                logger.info(
                    "realtime wallet subscription acknowledged wallet=%s monitored=%s desired=%s",
                    wallet_address,
                    len(runtime.realtime_subscription_monitored_wallets),
                    len(runtime.realtime_subscription_desired_wallets),
                )
                await persist_realtime_subscription_runtime(
                    sessionmaker=sessionmaker,
                    runtime=runtime,
                    settings=settings,
                )

        stream_task = asyncio.create_task(
            stream_user_fills(
                settings=settings,
                subscriptions=subscriptions,
                on_message=handle_message,
                on_subscribed=handle_subscribed,
                stop_event=stop_event,
            )
        )
        reason = None
        try:
            while not stop_event.is_set():
                done, _ = await asyncio.wait(
                    {stream_task},
                    timeout=settings.realtime_subscription_refresh_seconds,
                )
                if stream_task in done:
                    await stream_task
                    reason = "stream_closed"
                    break

                refreshed_wallet_addresses = await load_realtime_wallets(
                    sessionmaker=sessionmaker,
                    max_wallets=settings.max_realtime_wallets,
                    settings=settings,
                    allocation_cache=allocation_cache,
                )
                # A subscription that stayed unacknowledged for a whole refresh
                # interval gets a fresh connection.
                if runtime is not None and runtime.realtime_subscription_status == "connecting":
                    reason = "ack_timeout"
                    logger.warning(
                        "realtime subscription acknowledgement incomplete desired=%s monitored=%s",
                        ",".join(runtime.realtime_subscription_desired_wallets),
                        ",".join(runtime.realtime_subscription_monitored_wallets),
                    )
                    stream_task.cancel()
                    await asyncio.gather(stream_task, return_exceptions=True)
                    break
                if not refreshed_wallet_addresses:
                    logger.info(
                        "realtime wallet subscriptions emptied old=%s",
                        ",".join(subscriptions.wallets),
                    )
                    stream_task.cancel()
                    await asyncio.gather(stream_task, return_exceptions=True)
                    break
                previous_wallets = subscriptions.wallets
                if not subscriptions.update(refreshed_wallet_addresses):
                    if runtime is not None:
                        await persist_realtime_subscription_runtime(
                            sessionmaker=sessionmaker,
                            runtime=runtime,
                            settings=settings,
                        )
                    continue

                # The runtime learns the new wallets before the stream sends a
                # subscribe, so their acknowledgements are counted.
                if runtime is not None:
                    runtime.mark_realtime_subscription_changed(subscriptions.wallets)
                added = [
                    wallet for wallet in subscriptions.wallets if wallet not in previous_wallets
                ]
                removed = [
                    wallet for wallet in previous_wallets if wallet not in subscriptions.wallets
                ]
                logger.info(
                    "realtime wallet subscriptions changed added=%s removed=%s",
                    ",".join(added),
                    ",".join(removed),
                )
                if runtime is not None:
                    await persist_realtime_subscription_runtime(
                        sessionmaker=sessionmaker,
                        runtime=runtime,
                        settings=settings,
                    )
                await publish_event(
                    redis,
                    event_type="system",
                    channel="events:system",
                    message=(
                        "Realtime wallet subscriptions changed: "
                        f"{len(added)} added, {len(removed)} removed."
                    ),
                    payload={
                        "walletAddresses": list(subscriptions.wallets),
                        "added": added,
                        "removed": removed,
                    },
                )
        except TimeoutError:
            reason = "refresh_timeout"
            logger.info("refreshing realtime wallet subscriptions")
        except HyperliquidWebSocketError as exc:
            reason = disconnect_reason(exc)
            if runtime is not None:
                runtime.mark_realtime_subscription_disconnected(reason)
            logger.warning("realtime websocket disconnected: %s", exc)
            await publish_event(
                redis,
                event_type="system",
                channel="events:system",
                message="Realtime WebSocket disconnected.",
                payload={"error": str(exc)},
            )
            await sleep_until_stop(stop_event, settings.realtime_reconnect_seconds)
        finally:
            if not stream_task.done():
                stream_task.cancel()
                await asyncio.gather(stream_task, return_exceptions=True)
            if runtime is not None:
                runtime.mark_realtime_subscription_disconnected(
                    None if stop_event.is_set() else reason
                )
                await persist_realtime_subscription_runtime(
                    sessionmaker=sessionmaker,
                    runtime=runtime,
                    settings=settings,
                )


async def run_worker_heartbeat_loop(
    *,
    sessionmaker: Any,
    stop_event: asyncio.Event,
    settings: Any,
    service_started_at: datetime,
    trading_loops: bool,
    maintenance_loops: bool,
    runtime: WorkerRuntimeState | None = None,
) -> None:
    while not stop_event.is_set():
        try:
            async with sessionmaker() as session:
                await mark_worker_heartbeat(
                    session,
                    role=settings.worker_role,
                    trading_loops=trading_loops,
                    maintenance_loops=maintenance_loops,
                    started_at=service_started_at,
                    runtime_payload={
                        **(runtime.payload() if runtime is not None else {}),
                        "hyperliquidUsage": info_usage_snapshot(settings),
                    },
                )
                await session.commit()
        except Exception:
            logger.exception("worker heartbeat update failed role=%s", settings.worker_role)

        await sleep_until_stop(stop_event, settings.worker_heartbeat_interval_seconds)


async def persist_realtime_subscription_runtime(
    *,
    sessionmaker: Any,
    runtime: WorkerRuntimeState,
    settings: Any,
) -> None:
    try:
        async with sessionmaker() as session:
            await mark_realtime_subscription_state(
                session,
                status=runtime.realtime_subscription_status,
                desired_wallets=runtime.realtime_subscription_desired_wallets,
                monitored_wallets=runtime.realtime_subscription_monitored_wallets,
                worker_role=runtime.role,
                worker_instance_id=runtime.instance_id,
                reconnect_reason=runtime.last_disconnect_reason,
                disconnected_at=runtime.disconnected_at,
                recovery_seconds=runtime.last_recovery_seconds,
            )
            await record_wallet_monitoring_snapshot(
                session,
                monitored_wallets=runtime.realtime_subscription_monitored_wallets,
                settings=settings,
            )
            await session.commit()
    except Exception:
        logger.exception("realtime subscription state update failed role=%s", runtime.role)


async def run_market_price_cache_loop(
    *,
    price_cache: MarketPriceCache,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
) -> None:
    tasks: dict[str, asyncio.Task[None]] = {}
    try:
        while not stop_event.is_set():
            requested_dexes = await price_cache.requested_dexes()
            for dex in sorted(requested_dexes):
                if dex in tasks and not tasks[dex].done():
                    continue
                tasks[dex] = asyncio.create_task(
                    run_market_price_cache_subscription(
                        price_cache=price_cache,
                        redis=redis,
                        stop_event=stop_event,
                        settings=settings,
                        dex=dex,
                    )
                )
            await sleep_until_stop(
                stop_event,
                settings.trading_copy_market_price_cache_refresh_seconds,
            )
    finally:
        for task in tasks.values():
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks.values(), return_exceptions=True)


async def run_market_price_cache_subscription(
    *,
    price_cache: MarketPriceCache,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    dex: str,
) -> None:
    label = dex or "default"
    while not stop_event.is_set():

        async def handle_message(message: dict[str, Any]) -> None:
            channel = message.get("channel")
            if channel in {"subscriptionResponse", "pong"}:
                return
            if channel != "allMids":
                logger.debug("ignored market price websocket channel=%s", channel)
                return
            data = message.get("data")
            if not isinstance(data, dict):
                return
            mids = data.get("mids")
            if not isinstance(mids, dict):
                return
            updated = await price_cache.update_mids(mids, dex=dex)
            if updated > 0:
                logger.debug("market price cache updated dex=%s prices=%s", label, updated)

        try:
            logger.info("subscribing to allMids dex=%s", label)
            await stream_all_mids(
                settings=settings,
                dex=dex,
                on_message=handle_message,
                stop_event=stop_event,
            )
        except HyperliquidWebSocketError as exc:
            logger.warning("market price websocket disconnected dex=%s error=%s", label, exc)
            await publish_event(
                redis,
                event_type="system",
                channel="events:system",
                message=f"Market price WebSocket disconnected for {label}.",
                payload={"dex": dex, "error": str(exc)},
            )
            await sleep_until_stop(stop_event, settings.realtime_reconnect_seconds)


def worker_runs_trading(settings: Any) -> bool:
    return settings.worker_role in TRADING_WORKER_ROLES


def worker_runs_maintenance(settings: Any) -> bool:
    return settings.worker_role in MAINTENANCE_WORKER_ROLES


def worker_capabilities(settings: Any) -> tuple[str, ...]:
    capabilities: list[str] = []
    if worker_runs_trading(settings):
        capabilities.append("trading")
    if worker_runs_maintenance(settings):
        capabilities.append("maintenance")
    return tuple(capabilities)


def main() -> None:
    asyncio.run(run_worker())


async def load_realtime_wallets(
    *,
    sessionmaker: Any,
    max_wallets: int,
    settings: Any,
    allocation_cache: CopyAllocationCache | None = None,
) -> list[str]:
    if max_wallets <= 0:
        return []

    if copy_processing_enabled(settings):
        async with sessionmaker() as session:
            allocations = await refresh_copy_allocations(session, settings=settings)
            live_accounts = await load_live_accounts_for_source_copy(session, source_wallet="")
            await synchronize_live_copy_lanes(
                session,
                accounts=live_accounts,
                active_source_wallets={
                    source_wallet
                    for source_wallet, allocation in allocations.items()
                    if allocation.active
                },
            )
            await session.commit()
        store_copy_allocations(allocation_cache, allocations)
        # The allocation decides the slots for paper and live alike: candidates
        # first. Sources with exposure but no slot are followed by the exit watcher.
        return [
            allocation.source_wallet
            for allocation in allocations.values()
            if allocation.has_realtime_slot
        ][:max_wallets]

    tier_priority = case(
        (WatchedWallet.polling_tier == "active", 0),
        (WatchedWallet.copy_enabled.is_(True), 1),
        (WatchedWallet.polling_tier == "candidate", 2),
        else_=4,
    )
    async with sessionmaker() as session:
        paper_sources = select(
            func.lower(PaperPosition.source_wallet).label("source_wallet")
        ).where(PaperPosition.source_wallet != "")
        live_sources = select(
            func.lower(TradingPosition.source_wallet).label("source_wallet")
        ).where(
            TradingPosition.account_type == "live",
            TradingPosition.source_wallet != "",
            TradingPosition.source_wallet != LIVE_EXCHANGE_SOURCE,
        )
        open_sources = paper_sources.union_all(live_sources).subquery("open_copy_sources")
        retained_result = await session.execute(
            select(open_sources.c.source_wallet)
            .outerjoin(WalletScore, WalletScore.wallet_address == open_sources.c.source_wallet)
            .group_by(open_sources.c.source_wallet)
            .order_by(
                func.max(WalletScore.score).desc().nulls_last(),
                open_sources.c.source_wallet.asc(),
            )
            .limit(max_wallets)
        )
        retained_addresses = [
            str(address).lower() for address in retained_result.scalars().all() if address
        ]
        remaining_slots = max_wallets - len(retained_addresses)
        if remaining_slots <= 0:
            return retained_addresses

        candidate_query = (
            select(WatchedWallet.address)
            .outerjoin(WalletScore, WalletScore.wallet_address == WatchedWallet.address)
            .where(
                WatchedWallet.enabled.is_(True),
                WatchedWallet.polling_tier != "cooldown",
                (
                    (WalletScore.score > 0)
                    | WatchedWallet.polling_tier.in_(["active", "candidate"])
                    | WatchedWallet.copy_enabled.is_(True)
                ),
            )
            .order_by(
                WalletScore.score.desc().nulls_last(),
                tier_priority,
                desc(WatchedWallet.last_seen_fill_at).nulls_last(),
            )
            .limit(remaining_slots)
        )
        if retained_addresses:
            candidate_query = candidate_query.where(~WatchedWallet.address.in_(retained_addresses))

        result = await session.execute(candidate_query)
        candidate_addresses = [
            str(address).lower() for address in result.scalars().all() if address
        ]
        return retained_addresses + candidate_addresses


async def run_discovery_import_loop(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    interval_seconds: int,
    run_on_start: bool,
) -> None:
    wait_seconds: float = interval_seconds
    if run_on_start:
        async with sessionmaker() as session:
            plan = await load_discovery_start_plan(session, settings=settings)
        logger.info(
            "discovery start sources=%s unfinished_candidates=%s next_import_at=%s",
            ",".join(plan.sources) or "none",
            plan.unfinished_candidates,
            plan.next_import_at,
        )
        if plan.sources or plan.unfinished_candidates:
            await run_discovery_import_once(
                sessionmaker=sessionmaker,
                redis=redis,
                settings=settings,
                sources=plan.sources,
            )
        if plan.next_import_at is not None:
            wait_seconds = max(0.0, (plan.next_import_at - datetime.now(UTC)).total_seconds())

    await sleep_until_stop(stop_event, wait_seconds)
    while not stop_event.is_set():
        await run_discovery_import_once(
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
            sources=None,
        )
        await sleep_until_stop(stop_event, interval_seconds)


async def run_discovery_import_once(
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    sources: list[str] | None,
) -> None:
    try:
        async with sessionmaker() as session:
            result = await run_discovery_import(session, sources=sources, settings=settings)
        logger.info(
            "discovery import completed sources=%s fetched=%s candidates=%s "
            "inserted=%s skipped=%s failed_sources=%s backfilled=%s pool_inserted=%s",
            ",".join(result.requested_sources),
            result.fetched,
            result.candidate_count,
            result.inserted,
            result.skipped,
            result.failed_sources,
            result.backfill.backfilled if result.backfill else 0,
            result.backfill.pool_inserted if result.backfill else 0,
        )
        await publish_event(
            redis,
            event_type="discovery_import",
            channel="events:system",
            message=(
                "Discovery import completed: "
                f"{result.candidate_count} candidates, {result.inserted} inserted, "
                f"{result.backfill.pool_inserted if result.backfill else 0} added to pool."
            ),
            payload={
                "sources": result.requested_sources,
                "fetched": result.fetched,
                "candidateCount": result.candidate_count,
                "inserted": result.inserted,
                "updated": result.updated,
                "skipped": result.skipped,
                "failedSources": result.failed_sources,
                "prefilterAccepted": result.prefilter.accepted if result.prefilter else 0,
                "prefilterRejected": result.prefilter.rejected if result.prefilter else 0,
                "backfilled": result.backfill.backfilled if result.backfill else 0,
                "poolInserted": result.backfill.pool_inserted if result.backfill else 0,
                "poolDuplicate": result.backfill.pool_duplicate if result.backfill else 0,
                "backfillFailed": result.backfill.failed if result.backfill else 0,
                "limit": result.limit,
            },
        )
    except OperationCanceledError:
        logger.info("discovery import canceled at a safe checkpoint")
    except JobLockAlreadyHeldError as exc:
        logger.info("discovery import skipped: %s", exc)
    except Exception as exc:
        logger.exception("discovery import failed")
        await publish_event(
            redis,
            event_type="discovery_import_error",
            channel="events:system",
            message="Discovery import failed.",
            payload={"error": str(exc)},
        )


async def run_pool_fill_import_loop(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
) -> None:
    if not settings.pool_fill_import_run_on_worker_start:
        await sleep_until_stop(stop_event, settings.pool_fill_import_interval_seconds)
    elif settings.pool_fill_import_start_delay_seconds > 0:
        await sleep_until_stop(stop_event, settings.pool_fill_import_start_delay_seconds)

    while not stop_event.is_set():
        try:
            async with sessionmaker() as session:
                result = await import_due_pool_wallet_fills(
                    session,
                    limit=settings.pool_fill_import_batch_size,
                    days=settings.pool_fill_import_days,
                    max_pages=settings.pool_fill_import_max_pages,
                    min_wallet_interval_seconds=(
                        settings.pool_fill_import_min_wallet_interval_seconds
                    ),
                    overlap_seconds=settings.pool_fill_import_overlap_seconds,
                    max_batches=settings.pool_fill_import_max_batches,
                )
            logger.info(
                "pool fill import completed scanned=%s inserted=%s duplicate=%s failed=%s",
                result.scanned,
                result.inserted,
                result.duplicate,
                result.failed,
            )
            await publish_event(
                redis,
                event_type="pool_fill_import",
                channel="events:system",
                message=(
                    "Pool fill import completed: "
                    f"{result.imported_wallets} wallets, {result.inserted} new fills."
                ),
                payload={
                    "scanned": result.scanned,
                    "importedWallets": result.imported_wallets,
                    "fetched": result.fetched,
                    "inserted": result.inserted,
                    "duplicate": result.duplicate,
                    "failed": result.failed,
                    "limit": result.limit,
                },
            )
            if (
                worker_runs_trading(settings)
                and settings.paper_trading_enabled
                and settings.paper_copy_enabled
            ):
                await run_paper_copy_recovery_once(
                    sessionmaker=sessionmaker,
                    redis=redis,
                    settings=settings,
                    source_wallet=None,
                    price_cache=price_cache,
                )
            fills_changed = result.inserted > 0
            scoring_succeeded = False
            if settings.scoring_enabled and fills_changed:
                scoring_succeeded = await run_wallet_scoring_once(
                    sessionmaker=sessionmaker,
                    redis=redis,
                    settings=settings,
                )
            elif settings.scoring_enabled:
                logger.info("wallet scoring skipped because pool fill import added no new fills")
            if (
                settings.wallet_prune_after_pool_import_enabled
                and fills_changed
                and scoring_succeeded
            ):
                await run_wallet_prune_once(
                    sessionmaker=sessionmaker,
                    redis=redis,
                    settings=settings,
                )
            elif settings.wallet_prune_after_pool_import_enabled and fills_changed:
                logger.warning("wallet prune skipped because scoring did not succeed")
        except OperationCanceledError:
            logger.info("pool fill import canceled at a safe checkpoint")
        except JobLockAlreadyHeldError as exc:
            logger.info("pool fill import skipped: %s", exc)
        except Exception as exc:
            logger.exception("pool fill import failed")
            await publish_event(
                redis,
                event_type="pool_fill_import_error",
                channel="events:system",
                message="Pool fill import failed.",
                payload={"error": str(exc)},
            )

        await sleep_until_stop(stop_event, settings.pool_fill_import_interval_seconds)


async def run_scoring_loop(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
) -> None:
    if not settings.scoring_run_on_worker_start:
        await sleep_until_stop(stop_event, settings.scoring_interval_seconds)

    while not stop_event.is_set():
        await run_wallet_scoring_once(
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
        )
        await sleep_until_stop(stop_event, settings.scoring_interval_seconds)


async def run_wallet_scoring_once(
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
) -> bool:
    try:
        async with sessionmaker() as session:
            result = await recalculate_wallet_scores(session, settings=settings)
        logger.info(
            "wallet scoring completed total=%s scored=%s window_days=%s",
            result.total_wallets,
            result.scored_wallets,
            result.window_days,
        )
        await publish_event(
            redis,
            event_type="wallet_scoring",
            channel="events:system",
            message=(
                "Wallet scoring completed: "
                f"{result.scored_wallets} wallets over {result.window_days}d."
            ),
            payload=result.model_dump(mode="json"),
        )
        return True
    except OperationCanceledError:
        logger.info("wallet scoring canceled at a safe checkpoint")
        return False
    except JobLockAlreadyHeldError as exc:
        logger.info("wallet scoring skipped: %s", exc)
        return False
    except Exception as exc:
        logger.exception("wallet scoring failed")
        await publish_event(
            redis,
            event_type="wallet_scoring_error",
            channel="events:system",
            message="Wallet scoring failed.",
            payload={"error": str(exc)},
        )
        return False


async def run_paper_copy_recovery_loop(
    *,
    runtime: WorkerRuntimeState | None = None,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
    recovery_requests: CopyRecoveryRequests | None = None,
) -> None:
    async def recover(source_wallet: str | None) -> CopyBatchResult | None:
        return await run_paper_copy_recovery_once(
            runtime=runtime,
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
            source_wallet=source_wallet,
            price_cache=price_cache,
            log_lock_contention=source_wallet is None,
        )

    await run_copy_recovery_schedule(
        recover=recover,
        stop_event=stop_event,
        interval_seconds=settings.paper_copy_recovery_interval_seconds,
        recovery_requests=recovery_requests,
        retry_pending_exits=True,
    )


async def run_copy_recovery_schedule(
    *,
    recover: Callable[[str | None], Awaitable[CopyBatchResult | None]],
    stop_event: asyncio.Event,
    interval_seconds: float,
    recovery_requests: CopyRecoveryRequests | None,
    retry_pending_exits: bool = False,
) -> None:
    """Run a full recovery pass every interval, and requested sources right away."""

    clock = asyncio.get_running_loop()
    next_full_pass_at = clock.time() + interval_seconds
    while not stop_event.is_set():
        timeout = max(next_full_pass_at - clock.time(), 0)
        if recovery_requests is None:
            await sleep_until_stop(stop_event, timeout)
        else:
            await recovery_requests.wait(stop_event, timeout)
        if stop_event.is_set():
            return
        if recovery_requests is not None:
            for source_wallet, (due, attempt) in recovery_requests.take().items():
                started = monotonic()
                result = await recover(source_wallet)
                if retry_pending_exits:
                    logger.info(
                        "Paper recovery wake attempt=%d due_to_start_ms=%.1f elapsed_ms=%.1f "
                        "pending=%s",
                        attempt,
                        (started - due) * 1000,
                        (monotonic() - started) * 1000,
                        result.pending_closes if result is not None else "busy",
                    )
                if result is None or (retry_pending_exits and result.pending_closes):
                    recovery_requests.retry_later(source_wallet, attempt, busy=result is None)
        if clock.time() < next_full_pass_at:
            continue
        await recover(None)
        next_full_pass_at = clock.time() + interval_seconds


async def run_paper_copy_recovery_once(
    *,
    runtime: WorkerRuntimeState | None = None,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    source_wallet: str | None,
    price_cache: MarketPriceCache | None = None,
    log_lock_contention: bool = True,
) -> CopyBatchResult | None:
    """Replay stored fills for paper; None when another recovery holds the job lock."""

    try:
        async with sessionmaker() as session:
            async with job_lock(
                session,
                key="paper_copy_recovery",
                ttl_seconds=max(settings.paper_copy_recovery_interval_seconds * 3, 300),
            ):
                result = await process_paper_copy_recovery(
                    session,
                    source_wallet=source_wallet,
                    settings=settings,
                    price_cache=price_cache,
                )
        if result.processed_fills > 0 or result.skipped_fills > 0:
            logger.info(
                "paper copy recovery completed source_wallet=%s processed=%s skipped=%s",
                source_wallet or "all",
                result.processed_fills,
                result.skipped_fills,
            )
            await publish_event(
                redis,
                event_type="paper_copy_recovery",
                channel="events:fills",
                message=(
                    "Paper copy recovery completed: "
                    f"{result.processed_fills} processed, {result.skipped_fills} skipped"
                    f"{skip_reason_suffix(result.skip_reasons)}."
                ),
                payload={
                    "sourceWallet": source_wallet,
                    "processedFills": result.processed_fills,
                    "skippedFills": result.skipped_fills,
                    "accountsUpdated": result.accounts_updated,
                    "realizedPnlUsd": str(result.realized_pnl_usd),
                    "feeUsd": str(result.fee_usd),
                    "skipReasons": result.skip_reasons,
                },
            )
        if runtime is not None and source_wallet is None:
            runtime.loop("paper-copy-recovery").last_success_at = (
                None if result.recovery_failures else datetime.now(UTC)
            )
        return result
    except JobLockAlreadyHeldError as exc:
        log = logger.info if log_lock_contention else logger.debug
        log("paper copy recovery skipped: %s", exc)
        return None
    except Exception as exc:
        if runtime is not None and source_wallet is None:
            runtime.loop("paper-copy-recovery").last_success_at = None
        logger.exception("paper copy recovery failed source_wallet=%s", source_wallet or "all")
        await publish_event(
            redis,
            event_type="paper_copy_recovery_error",
            channel="events:system",
            message="Paper copy recovery failed.",
            payload={"sourceWallet": source_wallet, "error": str(exc)},
        )
        return CopyBatchResult()


async def run_live_copy_recovery_loop(
    *,
    runtime: WorkerRuntimeState | None = None,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
    recovery_requests: CopyRecoveryRequests | None = None,
) -> None:
    async def recover(source_wallet: str | None) -> CopyBatchResult | None:
        return await run_live_copy_recovery_once(
            runtime=runtime,
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
            source_wallet=source_wallet,
            price_cache=price_cache,
            log_lock_contention=source_wallet is None,
            origin=LIVE_COPY_ORIGIN_PERIODIC_RECOVERY,
        )

    await run_copy_recovery_schedule(
        recover=recover,
        stop_event=stop_event,
        interval_seconds=settings.paper_copy_recovery_interval_seconds,
        recovery_requests=recovery_requests,
    )


async def run_startup_copy_recovery_once(
    *,
    runtime: WorkerRuntimeState | None = None,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
) -> None:
    if live_copy_processing_enabled(settings):
        await run_live_copy_recovery_once(
            runtime=runtime,
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
            source_wallet=None,
            price_cache=price_cache,
            origin=LIVE_COPY_ORIGIN_STARTUP_RECOVERY,
        )
    if settings.paper_trading_enabled and settings.paper_copy_enabled:
        await run_paper_copy_recovery_once(
            runtime=runtime,
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
            source_wallet=None,
            price_cache=price_cache,
        )


@info_priority("exit")
async def run_live_copy_recovery_once(
    *,
    runtime: WorkerRuntimeState | None = None,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    source_wallet: str | None,
    price_cache: MarketPriceCache | None = None,
    log_lock_contention: bool = True,
    origin: LiveCopyProcessingOrigin = LIVE_COPY_ORIGIN_PERIODIC_RECOVERY,
) -> CopyBatchResult | None:
    """Queue stored fills for live; None when another recovery holds the job lock."""

    try:
        async with sessionmaker() as session:
            async with job_lock(
                session,
                key="live_copy_recovery",
                ttl_seconds=max(settings.paper_copy_recovery_interval_seconds * 3, 300),
            ):
                result = await process_live_copy_recovery(
                    session,
                    source_wallet=source_wallet,
                    settings=settings,
                    price_cache=price_cache,
                    origin=origin,
                )
        if result.processed_fills > 0 or result.skipped_fills > 0:
            logger.info(
                "live copy recovery enqueued source_wallet=%s work=%s",
                source_wallet or "all",
                result.processed_fills,
            )
            await publish_event(
                redis,
                event_type="live_copy_recovery_enqueued",
                channel="events:fills",
                message=f"Live copy recovery queued {result.processed_fills} source fills.",
                payload={
                    "sourceWallet": source_wallet,
                    "enqueuedWork": result.processed_fills,
                },
            )
        if runtime is not None and source_wallet is None:
            runtime.loop("live-copy-recovery").last_success_at = datetime.now(UTC)
        return result
    except JobLockAlreadyHeldError as exc:
        log = logger.info if log_lock_contention else logger.debug
        log("live copy recovery skipped: %s", exc)
        return None
    except Exception as exc:
        if runtime is not None and source_wallet is None:
            runtime.loop("live-copy-recovery").last_success_at = None
        logger.exception("live copy recovery failed source_wallet=%s", source_wallet or "all")
        await publish_event(
            redis,
            event_type="live_copy_recovery_error",
            channel="events:system",
            message="Live copy recovery failed.",
            payload={"sourceWallet": source_wallet, "error": str(exc)},
        )
        return CopyBatchResult()


async def run_live_trading_reconciliation_loop(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
) -> None:
    while not stop_event.is_set():
        await run_live_trading_reconciliation_once(
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
        )
        await sleep_until_stop(stop_event, settings.live_trading_reconciliation_interval_seconds)


@info_priority("exit")
async def run_live_trading_reconciliation_once(
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
) -> list[LiveReconciliationResult]:
    results: list[LiveReconciliationResult] = []
    failed_accounts: list[str] = []
    deferred_accounts: list[str] = []
    try:
        async with sessionmaker() as session:
            async with job_lock(
                session,
                key="live_trading_reconciliation",
                ttl_seconds=max(settings.live_trading_reconciliation_interval_seconds * 3, 300),
            ):
                dispatch_recovery = await recover_live_order_dispatches(
                    session,
                    settings=settings,
                )
                if dispatch_recovery.inspected > 0:
                    logger.info(
                        "live order dispatch recovery inspected=%s recovered=%s "
                        "dispatched=%s uncertain=%s failed=%s",
                        dispatch_recovery.inspected,
                        dispatch_recovery.recovered,
                        dispatch_recovery.dispatched,
                        dispatch_recovery.uncertain,
                        dispatch_recovery.failed,
                    )
                resumed_close_operations = await resume_live_close_all_operations(
                    session,
                    settings=settings,
                )
                if resumed_close_operations:
                    logger.info(
                        "live close-all recovery resumed=%s completed=%s",
                        len(resumed_close_operations),
                        sum(
                            result.operation_status == "completed"
                            for result in resumed_close_operations
                        ),
                    )
                account_keys_result = await session.scalars(
                    select(TradingAccount.key)
                    .where(
                        TradingAccount.account_type == "live",
                        TradingAccount.archived_at.is_(None),
                    )
                    .order_by(TradingAccount.key.asc())
                )
                account_keys = list(account_keys_result.all())
                for account_key in account_keys:
                    account = await session.scalar(
                        select(TradingAccount).where(
                            TradingAccount.key == account_key,
                            TradingAccount.account_type == "live",
                        )
                    )
                    if account is None:
                        continue
                    await session.commit()
                    try:
                        result = await reconcile_live_trading_account(
                            session,
                            account=account,
                            settings=settings,
                        )
                        recovered_attributions = await bootstrap_missing_live_source_attribution(
                            session,
                            accounts=[account],
                        )
                        if recovered_attributions:
                            logger.warning(
                                "recovered orphaned live source attribution account=%s "
                                "positions=%s",
                                account.key,
                                recovered_attributions,
                            )
                        await session.commit()
                        results.append(result)
                        await run_live_hard_stop(
                            session,
                            redis=redis,
                            account=account,
                            settings=settings,
                        )
                        await refresh_live_daily_loss_pause(
                            session,
                            account_key=account_key,
                            settings=settings,
                        )
                    except LiveReconciliationError as exc:
                        await session.rollback()
                        if exc.status_code == 409:
                            deferred_accounts.append(account_key)
                            logger.info(
                                "live trading reconciliation deferred because account execution "
                                "is busy account=%s",
                                account_key,
                            )
                        else:
                            failed_accounts.append(account_key)
                            logger.exception(
                                "live trading reconciliation failed account=%s",
                                account_key,
                            )
                    except Exception:
                        failed_accounts.append(account_key)
                        await session.rollback()
                        logger.exception(
                            "live trading reconciliation failed account=%s",
                            account_key,
                        )
    except JobLockAlreadyHeldError as exc:
        logger.info("live trading reconciliation skipped: %s", exc)
        return results
    except Exception as exc:
        logger.exception("live trading reconciliation failed")
        await publish_event(
            redis,
            event_type="live_trading_reconciliation_error",
            channel="events:system",
            message="Live trading reconciliation failed.",
            payload={"error": str(exc)},
        )
        return results

    if results or failed_accounts or deferred_accounts:
        partial_accounts = [result.account_key for result in results if result.status == "partial"]
        logger.info(
            "live trading reconciliation completed accounts=%s partial=%s failed=%s "
            "deferred=%s fills=%s positions=%s",
            len(results),
            len(partial_accounts),
            len(failed_accounts),
            len(deferred_accounts),
            sum(result.inserted_fills for result in results),
            sum(result.open_positions for result in results),
        )
        await publish_event(
            redis,
            event_type="live_trading_reconciliation",
            channel="events:system",
            message=(
                "Live trading reconciliation completed: "
                f"{len(results)} accounts, {sum(result.inserted_fills for result in results)} "
                "new fills."
            ),
            payload={
                "accounts": len(results),
                "failedAccounts": failed_accounts,
                "deferredAccounts": deferred_accounts,
                "partialAccounts": partial_accounts,
                "incompleteComponents": {
                    result.account_key: list(result.incomplete_components)
                    for result in results
                    if result.incomplete_components
                },
                "fetchedFills": sum(result.fetched_fills for result in results),
                "insertedFills": sum(result.inserted_fills for result in results),
                "updatedOrders": sum(result.updated_orders for result in results),
                "openPositions": sum(result.open_positions for result in results),
                "removedPositions": sum(result.removed_positions for result in results),
            },
        )
    return results


async def run_live_hard_stop(
    session: Any,
    *,
    redis: Any,
    account: TradingAccount,
    settings: Any,
) -> None:
    """Apply the hard stop to a freshly reconciled account; never fail the loop."""

    try:
        result = await enforce_live_hard_stop(session, account=account, settings=settings)
    except LiveTradingServiceError as exc:
        await session.rollback()
        logger.warning(
            "live hard stop deferred account=%s error=%s",
            account.key,
            str(exc) or exc.__class__.__name__,
        )
        return
    if result is None:
        return
    logger.warning(
        "live hard stop closing account=%s operation=%s submitted=%s remaining_failures=%s",
        account.key,
        result.operation_status,
        result.submitted_orders,
        result.failed_orders,
    )
    await publish_event(
        redis,
        event_type="live_hard_stop",
        channel="events:system",
        message=f"Hard stop drawdown reached on {account.key}; closing every position.",
        payload={
            "accountKey": account.key,
            "operationStatus": result.operation_status,
            "submittedOrders": result.submitted_orders,
            "failedOrders": result.failed_orders,
        },
        severity="error",
    )


async def run_wallet_prune_once(
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
) -> None:
    payload = {
        "dryRun": settings.wallet_prune_worker_dry_run,
        "limit": settings.wallet_prune_worker_limit,
    }
    try:
        async with sessionmaker() as session:
            async with job_lock(session, key="wallet_prune", ttl_seconds=4 * 60 * 60):
                await mark_operation_started(session, key="wallet_prune", payload=payload)
                result = await prune_all_wallets(
                    session,
                    dry_run=settings.wallet_prune_worker_dry_run,
                    low_score_min_closed_trades=(settings.wallet_prune_low_score_min_closed_trades),
                    low_score_threshold=settings.wallet_prune_low_score_threshold,
                    low_score_operator=settings.wallet_prune_low_score_operator,
                    min_closed_trades=settings.wallet_prune_min_closed_trades,
                    stale_fill_days=settings.wallet_prune_stale_fill_days,
                    max_drawdown_threshold_pct=settings.wallet_prune_max_drawdown_pct,
                    limit=settings.wallet_prune_worker_limit,
                    use_lock=False,
                )
                await mark_operation_succeeded(
                    session,
                    key="wallet_prune",
                    payload={
                        **payload,
                        "scannedWallets": result.scanned_wallets,
                        "candidateWallets": result.candidate_wallets,
                        "erroredWallets": result.errored_wallets,
                        "archivedWallets": result.archived_wallets,
                        "deletedFills": result.deleted_fills,
                    },
                )
        logger.info(
            "wallet prune completed scanned=%s candidates=%s archived_wallets=%s deleted_fills=%s",
            result.scanned_wallets,
            result.candidate_wallets,
            result.archived_wallets,
            result.deleted_fills,
        )
        await publish_event(
            redis,
            event_type="wallet_prune",
            channel="events:system",
            message=(
                "Wallet prune completed: "
                f"{result.archived_wallets} wallets archived, "
                f"{result.candidate_wallets} candidates."
            ),
            payload={
                **payload,
                "scannedWallets": result.scanned_wallets,
                "candidateWallets": result.candidate_wallets,
                "erroredWallets": result.errored_wallets,
                "archivedWallets": result.archived_wallets,
                "deletedFills": result.deleted_fills,
            },
        )
    except JobLockAlreadyHeldError as exc:
        logger.info("wallet prune skipped: %s", exc)
    except Exception as exc:
        logger.exception("wallet prune failed")
        async with sessionmaker() as session:
            await mark_operation_failed(
                session,
                key="wallet_prune",
                error=str(exc) or exc.__class__.__name__,
                payload=payload,
            )
        await publish_event(
            redis,
            event_type="wallet_prune_error",
            channel="events:system",
            message="Wallet prune failed.",
            payload={"error": str(exc)},
        )


async def handle_websocket_message(
    message: dict[str, Any],
    *,
    sessionmaker: Any,
    redis: Any,
    wallet_addresses: Collection[str],
    settings: Any,
    price_cache: MarketPriceCache | None = None,
    execution_queue: asyncio.Queue[RealtimeExecutionWorkItem] | None = None,
    live_copy_work_queue: asyncio.Queue[LiveCopyWorkWakeItem] | None = None,
    runtime: WorkerRuntimeState | None = None,
) -> None:
    channel = message.get("channel")
    if channel in {"subscriptionResponse", "pong"}:
        return
    if channel == "error":
        # A rejected subscribe or unsubscribe; an unacknowledged wallet makes
        # the realtime loop reconnect at its next refresh.
        logger.warning("realtime websocket error message=%s", message.get("data"))
        return
    if channel != "userFills":
        logger.debug("ignored websocket channel=%s", channel)
        return

    data = message.get("data")
    if not isinstance(data, dict):
        return

    raw_wallet_address = data.get("user")
    fills = data.get("fills")
    if not isinstance(raw_wallet_address, str) or not isinstance(fills, list):
        return

    wallet_address = raw_wallet_address.lower()
    if wallet_address not in wallet_addresses:
        return

    fill_payloads = [fill for fill in fills if isinstance(fill, dict)]
    if not fill_payloads:
        return

    is_snapshot = bool(data.get("isSnapshot"))
    received_at = datetime.now(UTC)
    async with sessionmaker() as session:
        stored = await store_realtime_fills(
            session,
            wallet_address=wallet_address,
            fills=fill_payloads,
            is_snapshot=is_snapshot,
            received_at=received_at,
        )

    if execution_queue is not None:
        if stored.inbox_id is not None:
            try:
                execution_queue.put_nowait(RealtimeExecutionWorkItem(inbox_id=stored.inbox_id))
                if runtime is not None:
                    runtime.mark_queue_state(
                        depth=execution_queue.qsize(),
                        capacity=execution_queue.maxsize,
                    )
            except asyncio.QueueFull:
                if runtime is not None:
                    runtime.mark_queue_state(
                        depth=execution_queue.qsize(),
                        capacity=execution_queue.maxsize,
                        dropped=True,
                    )
                logger.error(
                    "realtime execution wakeup queue full; durable inbox will replay wallet=%s",
                    stored.wallet_address,
                )
                await publish_event(
                    redis,
                    event_type="realtime_execution_queue_full",
                    channel="events:system",
                    message=(
                        "Realtime wakeup queue is full; the durable inbox will replay the work."
                    ),
                    payload={
                        "walletAddress": stored.wallet_address,
                        "inboxId": stored.inbox_id,
                    },
                    severity="error",
                )

    if live_copy_work_queue is not None and not stored.is_snapshot and stored.rows_for_execution:
        try:
            live_copy_work_queue.put_nowait(
                LiveCopyWorkWakeItem(wallet_address=stored.wallet_address)
            )
        except asyncio.QueueFull:
            logger.error(
                "live copy work wakeup queue full; durable work will replay wallet=%s",
                stored.wallet_address,
            )

    if execution_queue is not None or live_copy_work_queue is not None:
        return

    await process_stored_realtime_fills(
        stored,
        sessionmaker=sessionmaker,
        redis=redis,
        settings=settings,
        price_cache=price_cache,
    )


async def run_realtime_execution_loop(
    *,
    execution_queue: asyncio.Queue[RealtimeExecutionWorkItem],
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    intake_closed_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None,
    runtime: WorkerRuntimeState,
    copy_resources: CopyExecutionResources | None = None,
    paper_recovery_requests: CopyRecoveryRequests | None = None,
) -> None:
    claim_timeout_seconds = getattr(settings, "realtime_execution_claim_timeout_seconds", 300)
    retry_base_seconds = getattr(settings, "realtime_execution_retry_base_seconds", 5)

    async def renew(claimed: ClaimedRealtimeExecution, owner: str) -> None:
        while True:
            await asyncio.sleep(claim_timeout_seconds / 3)
            if not await renew_realtime_execution(
                sessionmaker, inbox_id=claimed.inbox_id, owner=owner
            ):
                raise RuntimeError("Lost realtime inbox claim")

    async def execute(claimed: ClaimedRealtimeExecution, owner: str) -> None:
        try:
            async with asyncio.TaskGroup() as lease:
                heartbeat = lease.create_task(renew(claimed, owner))
                await process_stored_realtime_fills(
                    claimed.stored,
                    sessionmaker=sessionmaker,
                    redis=redis,
                    settings=settings,
                    price_cache=price_cache,
                    copy_resources=copy_resources,
                    paper_recovery_requests=paper_recovery_requests,
                )
                heartbeat.cancel()
        except asyncio.CancelledError:
            try:
                await retry_realtime_execution(
                    sessionmaker,
                    inbox_id=claimed.inbox_id,
                    owner=owner,
                    attempt_count=claimed.attempt_count,
                    error="Realtime execution was interrupted by worker shutdown.",
                    retry_base_seconds=retry_base_seconds,
                    immediate=True,
                )
            except Exception:
                logger.exception(
                    "failed to release realtime execution claim during shutdown id=%s",
                    claimed.inbox_id,
                )
            raise
        except ExceptionGroup as failure:
            exc = failure.exceptions[0] if len(failure.exceptions) == 1 else failure
            returned = await retry_realtime_execution(
                sessionmaker,
                inbox_id=claimed.inbox_id,
                owner=owner,
                attempt_count=claimed.attempt_count,
                error=exc,
                retry_base_seconds=retry_base_seconds,
            )
            if not returned:
                logger.warning("lost realtime execution claim id=%s", claimed.inbox_id)
                return
            logger.exception(
                "realtime execution failed and was returned to the durable inbox id=%s",
                claimed.inbox_id,
            )
            await publish_event(
                redis,
                event_type="realtime_execution_retry",
                channel="events:system",
                message="Realtime execution failed and was scheduled for durable retry.",
                payload={
                    "inboxId": str(claimed.inbox_id),
                    "walletAddress": claimed.stored.wallet_address,
                    "attemptCount": claimed.attempt_count,
                    "error": str(exc),
                },
                severity="error",
            )
        else:
            completed = await complete_realtime_execution(
                sessionmaker,
                inbox_id=claimed.inbox_id,
                owner=owner,
            )
            if not completed:
                logger.warning(
                    "realtime execution completed after its inbox claim was lost id=%s",
                    claimed.inbox_id,
                )
            runtime.mark_progress("realtime-execution")

    async def wake() -> None:
        await execution_queue.get()
        execution_queue.task_done()
        runtime.mark_queue_state(
            depth=execution_queue.qsize(),
            capacity=execution_queue.maxsize,
        )

    active: dict[asyncio.Task[None], StoredRealtimeFills] = {}
    async with asyncio.TaskGroup() as group:
        while True:
            active = {task: item for task, item in active.items() if not task.done()}
            if len(active) >= REALTIME_EXECUTION_CONCURRENCY:
                await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                continue

            owner = f"{runtime.instance_id}:{uuid4()}"
            claimed = await claim_next_realtime_execution(
                sessionmaker,
                owner=owner,
                claim_timeout_seconds=claim_timeout_seconds,
                retry_base_seconds=retry_base_seconds,
                allow_snapshots=not any(item.is_snapshot for item in active.values()),
                busy_wallets=tuple(item.wallet_address for item in active.values()),
            )
            if claimed is not None:
                discard_realtime_wakeup(execution_queue, runtime=runtime)
                active[group.create_task(execute(claimed, owner))] = claimed.stored
                continue

            if stop_event.is_set() and intake_closed_event.is_set():
                if not active:
                    return
                # A finishing claim can unblock the next message for its wallet.
                await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                continue

            if active:
                waiter = group.create_task(wake())
                await asyncio.wait(
                    [waiter, *active],
                    timeout=DURABLE_QUEUE_POLL_FALLBACK_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                waiter.cancel()
            else:
                try:
                    await asyncio.wait_for(wake(), timeout=DURABLE_QUEUE_POLL_FALLBACK_SECONDS)
                except TimeoutError:
                    continue


def discard_realtime_wakeup(
    execution_queue: asyncio.Queue[RealtimeExecutionWorkItem],
    *,
    runtime: WorkerRuntimeState,
) -> None:
    try:
        execution_queue.get_nowait()
    except asyncio.QueueEmpty:
        return
    execution_queue.task_done()
    runtime.mark_queue_state(
        depth=execution_queue.qsize(),
        capacity=execution_queue.maxsize,
    )


async def run_live_copy_work_loop(
    *,
    work_queue: asyncio.Queue[LiveCopyWorkWakeItem],
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    intake_closed_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None,
    runtime: WorkerRuntimeState,
    copy_resources: CopyExecutionResources | None = None,
) -> None:
    """Consume the canonical source-fill work queue for live execution only."""

    owner = f"{runtime.instance_id}:live-copy-work"
    claim_timeout_seconds = getattr(
        settings,
        "realtime_execution_claim_timeout_seconds",
        300,
    )
    retry_base_seconds = getattr(
        settings,
        "realtime_execution_retry_base_seconds",
        5,
    )
    while True:
        claimed = await claim_next_live_copy_work(
            sessionmaker,
            owner=owner,
            claim_timeout_seconds=claim_timeout_seconds,
        )
        if claimed is not None:
            discard_live_copy_work_wakeup(work_queue)
            try:
                async with sessionmaker() as session:
                    wallet_fill = await load_claimed_live_copy_wallet_fill(
                        session,
                        work_id=claimed.id,
                        owner=owner,
                    )
                    if wallet_fill is None:
                        raise RuntimeError("Claimed live-copy work is missing its wallet fill.")
                    claimed_fill = source_fill_from_wallet_fill(wallet_fill)
                    if claimed.admitted_at:
                        claimed_fill["queueAdmittedAt"] = claimed.admitted_at.isoformat()
                    async with info_priority(fill_read_priority([claimed_fill])):
                        live_result = await process_live_copy_fills(
                            session,
                            source_wallet=claimed.wallet_address,
                            fills=[claimed_fill],
                            settings=settings,
                            price_cache=price_cache,
                            origin=claimed.origin,
                            realtime_observed_at=wallet_fill.received_at,
                            execution_claimed_at=claimed.claimed_at,
                            **live_copy_resource_kwargs(copy_resources),
                        )
            except asyncio.CancelledError:
                try:
                    await retry_live_copy_work(
                        sessionmaker,
                        work_id=claimed.id,
                        owner=owner,
                        attempt_count=claimed.attempt_count,
                        error="Live-copy work was interrupted by worker shutdown.",
                        retry_base_seconds=retry_base_seconds,
                        immediate=True,
                    )
                except Exception:
                    logger.exception(
                        "failed to release live-copy work claim during shutdown id=%s",
                        claimed.id,
                    )
                raise
            except LiveCopyProcessingDeferred as exc:
                await retry_live_copy_work(
                    sessionmaker,
                    work_id=claimed.id,
                    owner=owner,
                    attempt_count=claimed.attempt_count,
                    error=exc,
                    retry_base_seconds=max(
                        retry_base_seconds,
                        exc.retry_base_seconds or 0,
                    ),
                )
                logger.info(
                    "live-copy work deferred and was scheduled for durable retry "
                    "id=%s reason=%s attempt=%s",
                    claimed.id,
                    exc.reason,
                    claimed.attempt_count,
                )
                await publish_event(
                    redis,
                    event_type="live_copy_deferred",
                    channel="events:system",
                    message="Live copy work deferred and was scheduled for durable retry.",
                    payload={
                        "workId": str(claimed.id),
                        "walletAddress": claimed.wallet_address,
                        "sourceFillId": claimed.source_fill_id,
                        "reason": exc.reason,
                        "attemptCount": claimed.attempt_count,
                    },
                    severity="warning",
                )
            except Exception as exc:
                await retry_live_copy_work(
                    sessionmaker,
                    work_id=claimed.id,
                    owner=owner,
                    attempt_count=claimed.attempt_count,
                    error=exc,
                    retry_base_seconds=retry_base_seconds,
                )
                logger.exception(
                    "live-copy work failed and was scheduled for durable retry id=%s",
                    claimed.id,
                )
                await publish_event(
                    redis,
                    event_type="live_copy_work_retry",
                    channel="events:system",
                    message="Live copy work failed and was scheduled for durable retry.",
                    payload={
                        "workId": str(claimed.id),
                        "walletAddress": claimed.wallet_address,
                        "sourceFillId": claimed.source_fill_id,
                        "attemptCount": claimed.attempt_count,
                        "error": str(exc),
                    },
                    severity="error",
                )
            else:
                completed = await complete_live_copy_work(
                    sessionmaker,
                    work_id=claimed.id,
                    owner=owner,
                )
                if not completed:
                    logger.warning(
                        "live-copy work completed after its claim was lost id=%s",
                        claimed.id,
                    )
                if live_result.processed_fills > 0 or live_result.skipped_fills > 0:
                    await publish_event(
                        redis,
                        event_type="live_copy",
                        channel="events:fills",
                        message=(
                            f"Live copied {live_result.processed_fills} fills from "
                            f"{short_address(claimed.wallet_address)}"
                            f"{skip_reason_suffix(live_result.skip_reasons)}."
                        ),
                        payload={
                            "walletAddress": claimed.wallet_address,
                            "sourceFillId": claimed.source_fill_id,
                            "processedFills": live_result.processed_fills,
                            "skippedFills": live_result.skipped_fills,
                            "accountsUpdated": live_result.accounts_updated,
                            "skipReasons": live_result.skip_reasons,
                        },
                    )
                runtime.mark_progress("live-copy-work")
            continue

        if stop_event.is_set() and intake_closed_event.is_set():
            return

        try:
            await asyncio.wait_for(
                work_queue.get(),
                timeout=DURABLE_QUEUE_POLL_FALLBACK_SECONDS,
            )
        except TimeoutError:
            continue
        work_queue.task_done()


def discard_live_copy_work_wakeup(
    work_queue: asyncio.Queue[LiveCopyWorkWakeItem],
) -> None:
    try:
        work_queue.get_nowait()
    except asyncio.QueueEmpty:
        return
    work_queue.task_done()


async def catch_up_snapshot_fills(
    stored: StoredRealtimeFills,
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
) -> None:
    """Store the fills between the last complete poll and a snapshot."""

    try:
        async with sessionmaker() as session, HyperliquidClient(settings) as client:
            result = await catch_up_fills_after_snapshot(
                session,
                wallet_address=stored.wallet_address,
                oldest_snapshot_fill_ms=stored.oldest_fill_time_ms,
                observed_at=stored.observed_at or datetime.now(UTC),
                settings=settings,
                client=client,
            )
    except FillImportStorageLimitError as exc:
        # Retrying cannot help while the database is full; recovery still runs.
        logger.warning(
            "fill catch-up skipped wallet=%s error=%s",
            stored.wallet_address,
            exc,
        )
        await publish_event(
            redis,
            event_type="fill_catch_up_skipped",
            channel="events:system",
            message="Missed fills were not fetched because database storage is low.",
            payload={"walletAddress": stored.wallet_address, "error": str(exc)},
            severity="warning",
        )
        return

    if result.status != "imported":
        return
    logger.info(
        "fill catch-up wallet=%s inserted=%s complete=%s start_time_ms=%s",
        stored.wallet_address,
        result.inserted,
        result.history_complete,
        result.start_time_ms,
    )
    if result.inserted == 0 and result.history_complete:
        return
    await publish_event(
        redis,
        event_type="fill_catch_up",
        channel="events:fills" if result.history_complete else "events:system",
        message=(
            f"Fetched {result.inserted} missed fills for {short_address(stored.wallet_address)}."
            if result.history_complete
            else (
                f"Fetched {result.inserted} missed fills for "
                f"{short_address(stored.wallet_address)}, but older missed fills remain. "
                "Run app.cli.repair_fill_gaps to fetch them."
            )
        ),
        payload={
            "walletAddress": stored.wallet_address,
            "inserted": result.inserted,
            "historyComplete": result.history_complete,
            "startTimeMs": result.start_time_ms,
        },
        severity="info" if result.history_complete else "warning",
    )


async def process_stored_realtime_fills(
    stored: StoredRealtimeFills,
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
    copy_resources: CopyExecutionResources | None = None,
    paper_recovery_requests: CopyRecoveryRequests | None = None,
) -> None:
    presentation_events: list[dict[str, Any]] = []
    if stored.is_snapshot:
        # Recovery below replays stored fills, so the fills the snapshot left out
        # must be stored first. A failure raises and retries this inbox item.
        await catch_up_snapshot_fills(
            stored,
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
        )
        if live_copy_processing_enabled(settings):
            await run_live_copy_recovery_once(
                sessionmaker=sessionmaker,
                redis=redis,
                settings=settings,
                source_wallet=stored.wallet_address,
                price_cache=price_cache,
                log_lock_contention=False,
                origin=LIVE_COPY_ORIGIN_SNAPSHOT_RECOVERY,
            )
        if settings.paper_trading_enabled and settings.paper_copy_enabled:
            await run_paper_copy_recovery_once(
                sessionmaker=sessionmaker,
                redis=redis,
                settings=settings,
                source_wallet=stored.wallet_address,
                price_cache=price_cache,
                log_lock_contention=False,
            )
        presentation_events.append(
            {
                "event_type": "fill_snapshot",
                "channel": "events:fills",
                "message": (
                    f"Snapshot processed for {short_address(stored.wallet_address)}: "
                    f"{stored.inserted} new, {stored.duplicate} duplicate."
                ),
                "payload": {
                    "walletAddress": stored.wallet_address,
                    "fetched": stored.fetched,
                    "inserted": stored.inserted,
                    "duplicate": stored.duplicate,
                },
            }
        )
        await publish_event_batch(redis, presentation_events)
        return

    execution_rows = stored.rows_for_execution
    for fill in stored.inserted_rows:
        presentation_events.append(
            {
                "event_type": "fill",
                "channel": "events:fills",
                "message": (
                    f"{short_address(stored.wallet_address)} {fill['side']} "
                    f"{fill['coin']} @ {fill['price']}"
                ),
                "payload": {
                    "walletAddress": stored.wallet_address,
                    "fill": fill,
                },
            }
        )

    processing_errors: list[tuple[str, Exception]] = []
    if settings.paper_trading_enabled and settings.paper_copy_enabled and execution_rows:
        try:
            if price_cache is not None:
                await price_cache.request_dexes(
                    dex_from_coin(stored_fill.get("coin")) for stored_fill in execution_rows
                )
            async with sessionmaker() as session:
                async with info_priority(fill_read_priority(execution_rows)):
                    paper_result = await process_paper_copy_fills(
                        session,
                        source_wallet=stored.wallet_address,
                        fills=execution_rows,
                        settings=settings,
                        price_cache=price_cache,
                        **paper_copy_resource_kwargs(copy_resources),
                    )
            # Only realtime work wakes recovery. A retry never wakes itself.
            if paper_recovery_requests is not None and paper_result.pending_closes:
                paper_recovery_requests.request([stored.wallet_address])
            if paper_result.processed_fills > 0 or paper_result.skipped_fills > 0:
                presentation_events.append(
                    {
                        "event_type": "paper_copy",
                        "channel": "events:fills",
                        "message": (
                            f"Paper copied {paper_result.processed_fills} fills from "
                            f"{short_address(stored.wallet_address)}"
                            f"{skip_reason_suffix(paper_result.skip_reasons)}."
                        ),
                        "payload": {
                            "walletAddress": stored.wallet_address,
                            "processedFills": paper_result.processed_fills,
                            "skippedFills": paper_result.skipped_fills,
                            "accountsUpdated": paper_result.accounts_updated,
                            "realizedPnlUsd": str(paper_result.realized_pnl_usd),
                            "feeUsd": str(paper_result.fee_usd),
                            "skipReasons": paper_result.skip_reasons,
                        },
                    }
                )
        except Exception as exc:
            processing_errors.append(("paper", exc))
            logger.exception("paper copy processing failed wallet=%s", stored.wallet_address)
            presentation_events.append(
                {
                    "event_type": "paper_copy_error",
                    "channel": "events:system",
                    "message": "Paper copy processing failed.",
                    "payload": {
                        "walletAddress": stored.wallet_address,
                        "error": str(exc),
                    },
                    "severity": "error",
                }
            )

    await publish_event_batch(redis, presentation_events)
    if processing_errors:
        detail = "; ".join(
            f"{pipeline}: {str(error) or error.__class__.__name__}"
            for pipeline, error in processing_errors
        )
        raise RealtimeExecutionProcessingError(detail) from processing_errors[0][1]


def paper_copy_resource_kwargs(copy_resources: CopyExecutionResources | None) -> dict[str, Any]:
    if copy_resources is None:
        return {}
    return {
        "client": copy_resources.info_client,
        "allocation_cache": copy_resources.allocation_cache,
        "source_state_cache": copy_resources.source_state_cache,
    }


def live_copy_resource_kwargs(copy_resources: CopyExecutionResources | None) -> dict[str, Any]:
    if copy_resources is None:
        return {}
    return {
        **paper_copy_resource_kwargs(copy_resources),
        "trading_client": copy_resources.trading_client,
        "lane_sync_tracker": copy_resources.lane_sync_tracker,
    }


async def run_paper_risk_loop(
    *,
    sessionmaker: Any,
    stop_event: asyncio.Event,
    settings: Any,
    price_cache: MarketPriceCache | None = None,
) -> None:
    """Liquidate, charge funding, and snapshot equity for paper accounts like live ones.

    The same pass applies paper experiment time limits, which only experiment
    accounts have.
    """

    state = PaperRiskLoopState()
    async with HyperliquidClient(settings) as client:
        while not stop_event.is_set():
            await record_copy_policy_once(sessionmaker, settings=settings)
            result = await run_paper_risk_once(
                sessionmaker,
                client=client,
                settings=settings,
                state=state,
                price_cache=price_cache,
            )
            if result.liquidated or result.funding_payments:
                logger.info(
                    "paper risk pass liquidated=%s funding_payments=%s snapshots=%s",
                    result.liquidated,
                    result.funding_payments,
                    result.snapshots,
                )
            await run_paper_hard_stops(sessionmaker, client=client, settings=settings)
            await run_paper_time_limits_once(sessionmaker, client=client, settings=settings)
            await sleep_until_stop(stop_event, settings.paper_copy_risk_check_seconds)


async def run_paper_time_limits_once(
    sessionmaker: Any,
    *,
    client: HyperliquidClient,
    settings: Any,
) -> None:
    """Apply experiment time limits; a failure is logged and never stops the risk loop."""

    try:
        await run_paper_retained_source_time_limits(sessionmaker, client=client, settings=settings)
    except Exception:
        logger.exception("paper time limit pass failed")


async def record_copy_policy_once(sessionmaker: Any, *, settings: Any) -> None:
    """Keep the policy registry and the paper accounts on the running copy policy."""

    try:
        async with sessionmaker() as session:
            await record_copy_policy(session, settings=settings)
            await session.commit()
    except Exception:
        logger.exception("copy policy record failed")


async def run_source_state_warmup_loop(
    *,
    copy_resources: CopyExecutionResources,
    stop_event: asyncio.Event,
    settings: Any,
) -> None:
    """Keep copied sources' account states fresh so their adds skip the state lookup."""

    cache = copy_resources.source_state_cache
    if cache is None:
        return
    refresh_seconds = settings.trading_copy_source_state_refresh_seconds
    # Background priority: warm-up never delays an execution request.
    async with HyperliquidClient(settings) as client:
        while not stop_event.is_set():
            allocations = copy_resources.allocation_cache.fresh()
            if allocations is not None:
                await warm_source_state_cache(
                    client=client,
                    cache=cache,
                    source_wallets={
                        source_wallet
                        for source_wallet, allocation in allocations.items()
                        if allocation.active
                    },
                    refresh_after_seconds=refresh_seconds,
                )
            await sleep_until_stop(stop_event, refresh_seconds)


async def run_copy_exit_watch_loop(
    *,
    sessionmaker: Any,
    redis: Any,
    stop_event: asyncio.Event,
    settings: Any,
    copy_resources: CopyExecutionResources,
    runtime: WorkerRuntimeState,
    recovery_requests: Iterable[CopyRecoveryRequests],
) -> None:
    """Poll retained sources without a realtime slot and fetch the fills of their exits."""

    state = ExitWatchState()
    requests = tuple(recovery_requests)
    interval_seconds = float(settings.trading_copy_exit_watch_seconds)
    # Keep the watch cadence bounded, but prioritize reads for exposed sources.
    async with HyperliquidClient(settings, priority="exit") as client:
        while not stop_event.is_set():
            watch_pass = await run_copy_exit_watch_once(
                sessionmaker=sessionmaker,
                redis=redis,
                settings=settings,
                client=client,
                state=state,
                allocation_cache=copy_resources.allocation_cache,
                runtime=runtime,
                recovery_requests=requests,
            )
            poll_requests = watch_pass.poll_requests if watch_pass is not None else 0
            next_interval_seconds = exit_watch_interval_seconds(
                poll_requests=poll_requests,
                settings=settings,
            )
            if next_interval_seconds != interval_seconds:
                # Logged when it changes: more watched sources than the budget
                # share covers mean slower exits for retained sources.
                logger.info(
                    "exit watch interval seconds=%.1f configured=%s polls_per_pass=%s",
                    next_interval_seconds,
                    settings.trading_copy_exit_watch_seconds,
                    poll_requests,
                )
                interval_seconds = next_interval_seconds
            await sleep_until_stop(stop_event, interval_seconds)


async def run_copy_exit_watch_once(
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    client: HyperliquidClient,
    state: ExitWatchState,
    allocation_cache: CopyAllocationCache,
    runtime: WorkerRuntimeState,
    recovery_requests: tuple[CopyRecoveryRequests, ...],
) -> ExitWatchPass | None:
    allocations = allocation_cache.fresh()
    if allocations is None and not allocation_cache.overdue():
        # The worker just started: the realtime loop stores the first slots within seconds.
        return None
    await note_exit_watch_slots(state, known=allocations is not None, redis=redis)
    # The realtime loop refreshes the slots. When they are overdue that loop is
    # stalled and no source is known to be followed in real time, so the watch
    # covers every source with open copies instead of none.
    slot_sources = {
        source_wallet
        for source_wallet, allocation in (allocations or {}).items()
        if allocation.has_realtime_slot
    }
    async with sessionmaker() as session:
        markets = await load_exit_watch_markets(session, excluded_sources=slot_sources)
    watch_pass = await watch_source_exits(client=client, state=state, markets_by_source=markets)
    recover: list[str] = []
    for source_wallet, trigger in watch_pass.triggered.items():
        outcome = await catch_up_exit_fills(
            sessionmaker=sessionmaker,
            redis=redis,
            settings=settings,
            client=client,
            source_wallet=source_wallet,
            trigger=trigger,
        )
        state.settle(source_wallet, trigger, outcome)
        if outcome != "failed":
            # Also while fills are missing: recovery closes the copies of a
            # source that went flat from the source state, without its fills.
            recover.append(source_wallet)
    if recover:
        logger.info("exit watch requested copy recovery sources=%s", ",".join(recover))
        for requests in recovery_requests:
            requests.request(recover)
    try:
        async with sessionmaker() as session:
            await mark_exit_watch_state(
                session,
                watched_wallets=watch_pass.watched_sources,
                worker_instance_id=runtime.instance_id,
                poll_interval_seconds=exit_watch_interval_seconds(
                    poll_requests=watch_pass.poll_requests,
                    settings=settings,
                ),
            )
            await session.commit()
    except Exception:
        logger.exception("exit watch state update failed")
    return watch_pass


async def note_exit_watch_slots(state: ExitWatchState, *, known: bool, redis: Any) -> None:
    """Log and publish when the watch loses or regains the realtime slots."""

    if state.slots_unknown == (not known):
        return
    state.slots_unknown = not known
    if known:
        logger.info("exit watch follows the sources without a realtime slot again")
        return
    logger.warning(
        "exit watch follows every source with open copies: the realtime slots are overdue"
    )
    await publish_event(
        redis,
        event_type="system",
        channel="events:system",
        message=(
            "Realtime slots are overdue; the exit watch follows every source with open copies."
        ),
        payload={},
    )


async def catch_up_exit_fills(
    *,
    sessionmaker: Any,
    redis: Any,
    settings: Any,
    client: HyperliquidClient,
    source_wallet: str,
    trigger: ExitTrigger,
) -> ExitFillCatchUp:
    """Store the fills of a triggered source and say whether the exit's fills are in."""

    try:
        async with sessionmaker() as session:
            result = await catch_up_fills_since_last_poll(
                session,
                wallet_address=source_wallet,
                observed_at=datetime.now(UTC),
                settings=settings,
                client=client,
            )
    except FillImportStorageLimitError as exc:
        # Retrying cannot help while the database is full. Recovery still closes
        # copies of sources that went flat from the source state.
        logger.warning("exit watch fill catch-up skipped wallet=%s error=%s", source_wallet, exc)
        return "done"
    except Exception:
        logger.exception("exit watch fill catch-up failed wallet=%s", source_wallet)
        return "failed"
    if result.status != "imported":
        # No fill history to continue from; the pool fill import builds it.
        logger.warning(
            "exit watch cannot fetch fills wallet=%s status=%s", source_wallet, result.status
        )
        return "done"
    if result.inserted > 0:
        await publish_event(
            redis,
            event_type="copy_exit_watch",
            channel="events:fills",
            message=(
                f"Exit watch fetched {result.inserted} fills for {short_address(source_wallet)}."
            ),
            payload={
                "walletAddress": source_wallet,
                "inserted": result.inserted,
                "historyComplete": result.history_complete,
                "startTimeMs": result.start_time_ms,
            },
        )
    if not result.history_complete:
        return "incomplete"
    if exit_fills_missing(trigger, latest_fill_time_ms=result.latest_fill_time_ms):
        return "missing"
    return "done"


async def sleep_until_stop(stop_event: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except TimeoutError:
        pass


def short_address(address: str) -> str:
    return f"{address[:8]}...{address[-6:]}"


def skip_reason_suffix(skip_reasons: dict[str, int]) -> str:
    if not skip_reasons:
        return ""
    reasons = ", ".join(
        f"{reason} x{count}"
        for reason, count in sorted(skip_reasons.items(), key=lambda item: (-item[1], item[0]))
    )
    return f" ({reasons})"


if __name__ == "__main__":
    main()
