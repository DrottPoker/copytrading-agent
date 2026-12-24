import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.integrations.hyperliquid_ws_client import UserFillsSubscriptions
from app.services.copy_execution_cache import (
    AllocationSnapshotCache,
    LiveCopyLaneSyncTracker,
)
from app.services.copy_signal_service import SourceStateCache
from app.services.copy_types import CopyBatchResult
from app.services.discovery_service import DiscoveryStartPlan
from app.services.exit_watch_service import SourceObservation, WatchedPosition
from app.services.fill_catch_up_service import FillCatchUpResult
from app.services.job_lock_service import JobLockAlreadyHeldError
from app.services.live_copy_state_service import (
    LIVE_COPY_ORIGIN_REALTIME,
    LiveCopyProcessingDeferred,
)
from app.services.live_copy_work_service import ClaimedLiveCopyWork
from app.services.live_trading_errors import LiveReconciliationError
from app.services.realtime_execution_inbox_service import ClaimedRealtimeExecution
from app.services.realtime_fill_service import StoredRealtimeFills
from app.workers import monitor_worker


class DummySession:
    async def __aenter__(self) -> DummySession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        return None


def dummy_sessionmaker() -> DummySession:
    return DummySession()


@pytest.mark.asyncio
async def test_subscription_persistence_updates_monitoring_time_from_acknowledged_wallets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[tuple[str, ...]] = []

    async def fake_mark_state(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_record_snapshot(
        *_args: object,
        monitored_wallets: tuple[str, ...],
        **_kwargs: object,
    ) -> None:
        persisted.append(monitored_wallets)

    monkeypatch.setattr(monitor_worker, "mark_realtime_subscription_state", fake_mark_state)
    monkeypatch.setattr(monitor_worker, "record_wallet_monitoring_snapshot", fake_record_snapshot)
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))
    runtime.mark_realtime_subscription_connecting(["0xsource", "0xwaiting"])
    runtime.mark_realtime_subscription_acknowledged("0xsource")

    await monitor_worker.persist_realtime_subscription_runtime(
        sessionmaker=dummy_sessionmaker,
        runtime=runtime,
        settings=SimpleNamespace(realtime_subscription_refresh_seconds=15),
    )
    runtime.mark_realtime_subscription_disconnected()
    await monitor_worker.persist_realtime_subscription_runtime(
        sessionmaker=dummy_sessionmaker,
        runtime=runtime,
        settings=SimpleNamespace(realtime_subscription_refresh_seconds=15),
    )

    assert persisted == [("0xsource",), ()]


@pytest.mark.asyncio
async def test_handle_websocket_message_never_executes_live_copy_inline(monkeypatch) -> None:
    calls: list[str] = []
    published_events: list[str] = []
    stored_fill = {
        "coin": "HYPE",
        "externalFillId": "fill-1",
        "price": "60",
        "side": "buy",
    }

    async def fake_store_realtime_fills(*_args: object, **_kwargs: object) -> StoredRealtimeFills:
        return StoredRealtimeFills(
            wallet_address="0xsource",
            fetched=1,
            inserted=1,
            duplicate=0,
            is_snapshot=False,
            latest_fill_time_ms=1,
            inserted_rows=[stored_fill],
        )

    async def fake_process_live_copy_fills(
        *_args: object,
        **_kwargs: object,
    ) -> CopyBatchResult:
        raise AssertionError("live execution must be consumed from durable live-copy work")

    async def fake_process_paper_copy_fills(
        *_args: object,
        **_kwargs: object,
    ) -> CopyBatchResult:
        calls.append("paper")
        return CopyBatchResult(processed_fills=1)

    async def fake_publish_event(
        *_args: object,
        event_type: str,
        **_kwargs: object,
    ) -> None:
        published_events.append(event_type)

    monkeypatch.setattr(monitor_worker, "store_realtime_fills", fake_store_realtime_fills)
    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", fake_process_live_copy_fills)
    monkeypatch.setattr(monitor_worker, "process_paper_copy_fills", fake_process_paper_copy_fills)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish_event)

    settings = SimpleNamespace(
        live_trading_enabled=True,
        paper_trading_enabled=True,
        paper_copy_enabled=True,
    )
    message: dict[str, Any] = {
        "channel": "userFills",
        "data": {
            "user": "0xsource",
            "fills": [stored_fill],
            "isSnapshot": False,
        },
    }

    await monitor_worker.handle_websocket_message(
        message,
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        wallet_addresses=["0xsource"],
        settings=settings,
    )

    assert calls == ["paper"]
    assert published_events == ["fill", "paper_copy"]


@pytest.mark.asyncio
async def test_paper_execution_finishes_before_blocked_presentation_events(monkeypatch) -> None:
    sequence: list[str] = []
    execution_complete = asyncio.Event()
    publication_started = asyncio.Event()
    release_publication = asyncio.Event()
    stored = StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=1,
        duplicate=0,
        is_snapshot=False,
        latest_fill_time_ms=1,
        inserted_rows=[
            {
                "coin": "HYPE",
                "externalFillId": "fill-1",
                "price": "60",
                "side": "buy",
            }
        ],
    )

    async def fake_live(*_args: object, **_kwargs: object) -> CopyBatchResult:
        raise AssertionError("legacy inbox processing must not execute live copy")

    async def fake_paper(*_args: object, **_kwargs: object) -> CopyBatchResult:
        sequence.append("paper")
        execution_complete.set()
        return CopyBatchResult(processed_fills=1)

    async def blocking_publish(
        *_args: object,
        event_type: str,
        **_kwargs: object,
    ) -> None:
        sequence.append(f"event:{event_type}")
        publication_started.set()
        await release_publication.wait()

    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", fake_live)
    monkeypatch.setattr(monitor_worker, "process_paper_copy_fills", fake_paper)
    monkeypatch.setattr(monitor_worker, "publish_event", blocking_publish)
    task = asyncio.create_task(
        monitor_worker.process_stored_realtime_fills(
            stored,
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            settings=SimpleNamespace(
                live_trading_enabled=True,
                paper_trading_enabled=True,
                paper_copy_enabled=True,
            ),
        )
    )

    await asyncio.wait_for(execution_complete.wait(), timeout=1)
    await asyncio.wait_for(publication_started.wait(), timeout=1)

    assert sequence[0] == "paper"
    assert all(item.startswith("event:") for item in sequence[1:])
    assert task.done() is False

    release_publication.set()
    await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
async def test_duplicate_realtime_fill_reaches_paper_but_not_inline_live_execution(
    monkeypatch,
) -> None:
    copied_rows: list[tuple[str, list[dict[str, Any]]]] = []
    published_events: list[str] = []
    execution_row = {
        "coin": "HYPE",
        "externalFillId": "poll-inserted-fill",
        "price": "60",
        "side": "buy",
        "size": "1",
        "timestampMs": 1,
        "rawJson": {"dir": "Open Long"},
    }
    stored = StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=0,
        duplicate=1,
        is_snapshot=False,
        latest_fill_time_ms=1,
        inserted_rows=[],
        execution_rows=[execution_row],
    )

    async def fake_live(
        *_args: object,
        fills: list[dict[str, Any]],
        **_kwargs: object,
    ) -> CopyBatchResult:
        raise AssertionError("live execution must use the live-copy work queue")

    async def fake_paper(
        *_args: object,
        fills: list[dict[str, Any]],
        **_kwargs: object,
    ) -> CopyBatchResult:
        copied_rows.append(("paper", fills))
        return CopyBatchResult(processed_fills=1)

    async def fake_publish(
        *_args: object,
        event_type: str,
        **_kwargs: object,
    ) -> None:
        published_events.append(event_type)

    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", fake_live)
    monkeypatch.setattr(monitor_worker, "process_paper_copy_fills", fake_paper)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)

    await monitor_worker.process_stored_realtime_fills(
        stored,
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        settings=SimpleNamespace(
            live_trading_enabled=True,
            paper_trading_enabled=True,
            paper_copy_enabled=True,
        ),
    )

    assert copied_rows == [("paper", [execution_row])]
    assert published_events == ["paper_copy"]


@pytest.mark.asyncio
async def test_presentation_event_batch_has_bounded_overall_timeout(monkeypatch) -> None:
    started = 0

    async def blocked_publish(*_args: object, **_kwargs: object) -> None:
        nonlocal started
        started += 1
        await asyncio.Event().wait()

    monkeypatch.setattr(monitor_worker, "publish_event", blocked_publish)
    monkeypatch.setattr(monitor_worker, "RUNTIME_EVENT_BATCH_TIMEOUT_SECONDS", 0.01)
    events = [
        {
            "event_type": "fill",
            "channel": "events:fills",
            "message": f"Fill {index}",
            "payload": {},
        }
        for index in range(100)
    ]

    await asyncio.wait_for(
        monitor_worker.publish_event_batch(object(), events),
        timeout=1,
    )

    assert 0 < started <= monitor_worker.RUNTIME_EVENT_BATCH_CONCURRENCY


@pytest.mark.asyncio
async def test_handle_websocket_snapshot_prioritizes_live_recovery(monkeypatch) -> None:
    calls: list[tuple[str, bool | None]] = []

    async def fake_store_realtime_fills(*_args: object, **_kwargs: object) -> StoredRealtimeFills:
        return StoredRealtimeFills(
            wallet_address="0xsource",
            fetched=1,
            inserted=0,
            duplicate=1,
            is_snapshot=True,
            latest_fill_time_ms=1,
            inserted_rows=[],
        )

    async def fake_live_recovery_once(*_args: object, **kwargs: object) -> CopyBatchResult:
        calls.append(("live", kwargs.get("log_lock_contention")))
        return CopyBatchResult()

    async def fake_paper_recovery_once(*_args: object, **kwargs: object) -> CopyBatchResult:
        calls.append(("paper", kwargs.get("log_lock_contention")))
        return CopyBatchResult()

    async def fake_publish_event(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_catch_up(*_args: object, **_kwargs: object) -> None:
        calls.append(("catch_up", None))

    monkeypatch.setattr(monitor_worker, "store_realtime_fills", fake_store_realtime_fills)
    monkeypatch.setattr(monitor_worker, "catch_up_snapshot_fills", fake_catch_up)
    monkeypatch.setattr(monitor_worker, "run_live_copy_recovery_once", fake_live_recovery_once)
    monkeypatch.setattr(monitor_worker, "run_paper_copy_recovery_once", fake_paper_recovery_once)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish_event)

    settings = SimpleNamespace(
        live_trading_enabled=True,
        paper_trading_enabled=True,
        paper_copy_enabled=True,
    )
    message: dict[str, Any] = {
        "channel": "userFills",
        "data": {
            "user": "0xsource",
            "fills": [{"coin": "HYPE", "externalFillId": "fill-1"}],
            "isSnapshot": True,
        },
    }

    await monitor_worker.handle_websocket_message(
        message,
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        wallet_addresses=["0xsource"],
        settings=settings,
    )

    # Missed fills are stored before recovery replays them.
    assert calls == [("catch_up", None), ("live", False), ("paper", False)]


class FakeCatchUpClient:
    def __init__(self, _settings: object) -> None:
        return None

    async def __aenter__(self) -> FakeCatchUpClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


def snapshot_for_catch_up() -> StoredRealtimeFills:
    return StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=1,
        duplicate=0,
        is_snapshot=True,
        latest_fill_time_ms=2_000,
        inserted_rows=[],
        observed_at=datetime(2026, 11, 27, tzinfo=UTC),
        oldest_fill_time_ms=1_000,
    )


@pytest.mark.asyncio
async def test_snapshot_catch_up_passes_the_snapshot_coverage(monkeypatch) -> None:
    received: dict[str, Any] = {}
    published: list[tuple[str, str]] = []

    async def fake_catch_up(_session: object, **kwargs: Any) -> Any:
        received.update(kwargs)
        return FillCatchUpResult(
            status="imported", inserted=0, history_complete=False, start_time_ms=500
        )

    async def fake_publish(
        *_args: object, event_type: str, severity: str, **_kwargs: object
    ) -> None:
        published.append((event_type, severity))

    monkeypatch.setattr(monitor_worker, "HyperliquidClient", FakeCatchUpClient)
    monkeypatch.setattr(monitor_worker, "catch_up_fills_after_snapshot", fake_catch_up)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)

    await monitor_worker.catch_up_snapshot_fills(
        snapshot_for_catch_up(),
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        settings=SimpleNamespace(),
    )

    assert received["wallet_address"] == "0xsource"
    assert received["oldest_snapshot_fill_ms"] == 1_000
    assert received["observed_at"] == datetime(2026, 11, 27, tzinfo=UTC)
    # Older missed fills that did not fit the page budget are reported.
    assert published == [("fill_catch_up", "warning")]


@pytest.mark.asyncio
async def test_snapshot_catch_up_skips_when_storage_is_low(monkeypatch) -> None:
    published: list[str] = []

    async def full_database(*_args: object, **_kwargs: object) -> Any:
        raise monitor_worker.FillImportStorageLimitError("Database storage is too low.")

    async def fake_publish(*_args: object, event_type: str, **_kwargs: object) -> None:
        published.append(event_type)

    monkeypatch.setattr(monitor_worker, "HyperliquidClient", FakeCatchUpClient)
    monkeypatch.setattr(monitor_worker, "catch_up_fills_after_snapshot", full_database)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)

    await monitor_worker.catch_up_snapshot_fills(
        snapshot_for_catch_up(),
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        settings=SimpleNamespace(),
    )

    assert published == ["fill_catch_up_skipped"]


@pytest.mark.asyncio
async def test_snapshot_catch_up_failure_retries_the_snapshot(monkeypatch) -> None:
    async def unreachable(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("Hyperliquid is unreachable.")

    monkeypatch.setattr(monitor_worker, "HyperliquidClient", FakeCatchUpClient)
    monkeypatch.setattr(monitor_worker, "catch_up_fills_after_snapshot", unreachable)

    # The error reaches the inbox loop, which schedules a durable retry.
    with pytest.raises(RuntimeError, match="unreachable"):
        await monitor_worker.process_stored_realtime_fills(
            snapshot_for_catch_up(),
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            settings=SimpleNamespace(
                live_trading_enabled=False,
                paper_trading_enabled=True,
                paper_copy_enabled=True,
            ),
        )


@pytest.mark.asyncio
async def test_monitor_services_waits_for_existing_capability_lease(monkeypatch, caplog) -> None:
    attempts = 0
    sleeps: list[int] = []

    async def fake_run_monitor_services(**_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise monitor_worker.WorkerCapabilityLeaseUnavailableError(
                "Worker capability is already owned: worker_runtime:trading."
            )

    async def fake_sleep(_stop_event: asyncio.Event, seconds: int) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(monitor_worker, "run_monitor_services", fake_run_monitor_services)
    monkeypatch.setattr(monitor_worker, "sleep_until_stop", fake_sleep)
    caplog.set_level("INFO")

    await monitor_worker.run_monitor_services_with_lease_retry(
        sessionmaker=object(),
        redis=object(),
        stop_event=asyncio.Event(),
        settings=SimpleNamespace(worker_loop_restart_delay_seconds=5),
    )

    assert attempts == 2
    assert sleeps == [5]
    assert "worker capability lease is still owned" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.asyncio
async def test_busy_scheduled_live_reconciliation_is_deferred(monkeypatch, caplog) -> None:
    published_payloads: list[dict[str, object]] = []

    class ScalarResult:
        def all(self) -> list[str]:
            return ["live-account"]

    class ReconciliationSession(DummySession):
        async def scalars(self, _statement: object) -> ScalarResult:
            return ScalarResult()

        async def scalar(self, _statement: object) -> SimpleNamespace:
            return SimpleNamespace(key="live-account", account_type="live")

        async def commit(self) -> None:
            pass

        async def rollback(self) -> None:
            pass

    @asynccontextmanager
    async def fake_job_lock(*_args: object, **_kwargs: object):
        yield

    async def fake_dispatch_recovery(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(inspected=0)

    async def fake_resume_close_all(*_args: object, **_kwargs: object) -> list[object]:
        return []

    async def busy_reconciliation(*_args: object, **_kwargs: object) -> None:
        raise LiveReconciliationError(
            "Live execution or reconciliation is already running for this account.",
            status_code=409,
        )

    async def capture_event(*_args: object, payload: dict[str, object], **_kwargs: object) -> None:
        published_payloads.append(payload)

    monkeypatch.setattr(monitor_worker, "job_lock", fake_job_lock)
    monkeypatch.setattr(monitor_worker, "recover_live_order_dispatches", fake_dispatch_recovery)
    monkeypatch.setattr(monitor_worker, "resume_live_close_all_operations", fake_resume_close_all)
    monkeypatch.setattr(monitor_worker, "reconcile_live_trading_account", busy_reconciliation)
    monkeypatch.setattr(monitor_worker, "publish_event", capture_event)
    caplog.set_level("INFO")

    results = await monitor_worker.run_live_trading_reconciliation_once(
        sessionmaker=ReconciliationSession,
        redis=object(),
        settings=SimpleNamespace(live_trading_reconciliation_interval_seconds=30),
    )

    assert results == []
    assert published_payloads[-1]["deferredAccounts"] == ["live-account"]
    assert published_payloads[-1]["failedAccounts"] == []
    assert "reconciliation deferred because account execution is busy" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.asyncio
async def test_startup_copy_recovery_prioritizes_live_recovery(monkeypatch) -> None:
    calls: list[str] = []

    async def fake_live_recovery_once(*_args: object, **_kwargs: object) -> CopyBatchResult:
        calls.append("live")
        return CopyBatchResult()

    async def fake_paper_recovery_once(*_args: object, **_kwargs: object) -> CopyBatchResult:
        calls.append("paper")
        return CopyBatchResult()

    monkeypatch.setattr(monitor_worker, "run_live_copy_recovery_once", fake_live_recovery_once)
    monkeypatch.setattr(monitor_worker, "run_paper_copy_recovery_once", fake_paper_recovery_once)

    settings = SimpleNamespace(
        live_trading_enabled=True,
        paper_trading_enabled=True,
        paper_copy_enabled=True,
    )

    await monitor_worker.run_startup_copy_recovery_once(
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        settings=settings,
    )

    assert calls == ["live", "paper"]


@pytest.mark.asyncio
async def test_runtime_event_failure_is_best_effort(monkeypatch) -> None:
    async def failing_publish(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(monitor_worker, "publish_realtime_event", failing_publish)

    result = await monitor_worker.publish_event(
        object(),
        event_type="fill",
        channel="events:fills",
        message="Fill persisted.",
        payload={"walletAddress": "0xsource"},
    )

    assert result is None


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("all", ("trading", "maintenance")),
        ("trading", ("trading",)),
        ("maintenance", ("maintenance",)),
    ],
)
def test_worker_role_capability_mapping(role: str, expected: tuple[str, ...]) -> None:
    assert monitor_worker.worker_capabilities(SimpleNamespace(worker_role=role)) == expected


@pytest.mark.parametrize(
    ("inserted", "scoring_result", "expected_calls"),
    [
        (1, False, ["import", "scoring"]),
        (1, True, ["import", "scoring", "prune"]),
        (0, True, ["import"]),
    ],
)
@pytest.mark.asyncio
async def test_pool_import_scores_only_when_new_fills_exist(
    monkeypatch,
    inserted: int,
    scoring_result: bool,
    expected_calls: list[str],
) -> None:
    calls: list[str] = []
    stop_event = asyncio.Event()

    async def fake_import(*_args: object, **_kwargs: object) -> SimpleNamespace:
        calls.append("import")
        return SimpleNamespace(
            scanned=1,
            imported_wallets=1,
            fetched=1,
            inserted=inserted,
            duplicate=0,
            failed=0,
            limit=10,
        )

    async def fake_scoring(*_args: object, **_kwargs: object) -> bool:
        calls.append("scoring")
        return scoring_result

    async def fake_prune(*_args: object, **_kwargs: object) -> None:
        calls.append("prune")

    async def fake_publish(*_args: object, **_kwargs: object) -> None:
        return None

    async def stop_after_iteration(event: asyncio.Event, _seconds: int) -> None:
        event.set()

    monkeypatch.setattr(monitor_worker, "import_due_pool_wallet_fills", fake_import)
    monkeypatch.setattr(monitor_worker, "run_wallet_scoring_once", fake_scoring)
    monkeypatch.setattr(monitor_worker, "run_wallet_prune_once", fake_prune)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)
    monkeypatch.setattr(monitor_worker, "sleep_until_stop", stop_after_iteration)

    settings = SimpleNamespace(
        worker_role="maintenance",
        pool_fill_import_run_on_worker_start=True,
        pool_fill_import_start_delay_seconds=0,
        pool_fill_import_interval_seconds=600,
        pool_fill_import_batch_size=10,
        pool_fill_import_days=30,
        pool_fill_import_max_pages=5,
        pool_fill_import_min_wallet_interval_seconds=600,
        pool_fill_import_overlap_seconds=300,
        pool_fill_import_max_batches=1,
        paper_trading_enabled=True,
        paper_copy_enabled=True,
        scoring_enabled=True,
        wallet_prune_after_pool_import_enabled=True,
    )

    await monitor_worker.run_pool_fill_import_loop(
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=stop_event,
        settings=settings,
    )

    assert calls == expected_calls


@pytest.mark.parametrize(
    ("sources", "unfinished", "next_import_in", "run_on_start", "expected"),
    [
        # Everything was read recently: wait for the regular time.
        ([], 0, 3600, True, [("wait", 3600), ("import", None), ("wait", 21600)]),
        # A cut off import is finished first, without reading a source again.
        ([], 3, 3600, True, [("import", []), ("wait", 3600), ("import", None), ("wait", 21600)]),
        (["new"], 0, 3600, True, [("import", ["new"]), ("wait", 3600)]),
        # Nothing was read within the interval, so it counts from this start.
        (["all"], 0, None, True, [("import", ["all"]), ("wait", 21600)]),
        # The start import outlasted the wait.
        (["new"], 0, -60, True, [("import", ["new"]), ("wait", 0)]),
        ([], 3, 3600, False, [("wait", 21600), ("import", None), ("wait", 21600)]),
    ],
)
@pytest.mark.asyncio
async def test_discovery_import_loop_keeps_its_times_over_a_restart(
    monkeypatch: pytest.MonkeyPatch,
    sources: list[str],
    unfinished: int,
    next_import_in: int | None,
    run_on_start: bool,
    expected: list[tuple[str, Any]],
) -> None:
    calls: list[tuple[str, Any]] = []

    async def fake_plan(*_args: object, **_kwargs: object) -> DiscoveryStartPlan:
        return DiscoveryStartPlan(
            sources=sources,
            unfinished_candidates=unfinished,
            next_import_at=(
                None
                if next_import_in is None
                else datetime.now(UTC) + timedelta(seconds=next_import_in)
            ),
        )

    async def fake_import(*_args: object, sources: list[str] | None, **_kwargs: object) -> None:
        calls.append(("import", sources))
        raise JobLockAlreadyHeldError("only the call matters here")

    async def fake_sleep(event: asyncio.Event, seconds: float) -> None:
        # To the nearest ten seconds, since the time to the next import runs down.
        calls.append(("wait", round(seconds, -1)))
        if len(calls) >= len(expected):
            event.set()

    monkeypatch.setattr(monitor_worker, "load_discovery_start_plan", fake_plan)
    monkeypatch.setattr(monitor_worker, "run_discovery_import", fake_import)
    monkeypatch.setattr(monitor_worker, "sleep_until_stop", fake_sleep)

    await monitor_worker.run_discovery_import_loop(
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=asyncio.Event(),
        settings=object(),
        interval_seconds=21600,
        run_on_start=run_on_start,
    )

    assert calls == expected


@pytest.mark.asyncio
async def test_realtime_queue_overflow_preserves_durable_inbox_work(monkeypatch) -> None:
    persisted: list[StoredRealtimeFills] = []
    published_events: list[str] = []
    existing = StoredRealtimeFills(
        wallet_address="0xexisting",
        fetched=1,
        inserted=1,
        duplicate=0,
        is_snapshot=False,
        latest_fill_time_ms=1,
        inserted_rows=[{"externalFillId": "existing-fill"}],
        inbox_id="existing-inbox",
    )
    stored = StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=1,
        duplicate=0,
        is_snapshot=False,
        latest_fill_time_ms=2,
        inserted_rows=[{"externalFillId": "durable-fill"}],
        inbox_id="durable-inbox",
    )
    execution_queue: asyncio.Queue[monitor_worker.RealtimeExecutionWorkItem] = asyncio.Queue(
        maxsize=1
    )
    execution_queue.put_nowait(
        monitor_worker.RealtimeExecutionWorkItem(inbox_id=existing.inbox_id or "")
    )
    runtime = monitor_worker.WorkerRuntimeState(
        role="trading",
        capabilities=("trading",),
        realtime_queue_capacity=1,
    )

    async def fake_store(*_args: object, **_kwargs: object) -> StoredRealtimeFills:
        persisted.append(stored)
        return stored

    async def fake_publish(
        *_args: object,
        event_type: str,
        **_kwargs: object,
    ) -> None:
        published_events.append(event_type)

    monkeypatch.setattr(monitor_worker, "store_realtime_fills", fake_store)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)

    await monitor_worker.handle_websocket_message(
        {
            "channel": "userFills",
            "data": {
                "user": "0xsource",
                "fills": [{"coin": "HYPE", "externalFillId": "durable-fill"}],
                "isSnapshot": False,
            },
        },
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        wallet_addresses=["0xsource"],
        settings=SimpleNamespace(),
        execution_queue=execution_queue,
        runtime=runtime,
    )

    queued = execution_queue.get_nowait()
    execution_queue.task_done()
    assert persisted == [stored]
    assert queued.inbox_id == "existing-inbox"
    assert published_events == ["realtime_execution_queue_full"]
    assert runtime.realtime_queue_depth == 1
    assert runtime.realtime_queue_capacity == 1
    assert runtime.realtime_queue_dropped == 1


@pytest.mark.asyncio
async def test_realtime_execution_loop_replays_durable_duplicate_fill_without_wakeup(
    monkeypatch,
) -> None:
    inbox_id = uuid4()
    stored = StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=0,
        duplicate=1,
        is_snapshot=False,
        latest_fill_time_ms=2,
        inserted_rows=[],
        execution_rows=[{"externalFillId": "duplicate-fill"}],
        inbox_id=str(inbox_id),
    )
    claims = [
        ClaimedRealtimeExecution(
            inbox_id=inbox_id,
            stored=stored,
            attempt_count=1,
        ),
        None,
    ]
    processed: list[str] = []
    completed: list[object] = []

    async def fake_claim(*_args: object, **_kwargs: object):
        return claims.pop(0) if claims else None

    async def fake_process(item: StoredRealtimeFills, **_kwargs: object) -> None:
        processed.extend(str(row["externalFillId"]) for row in item.rows_for_execution)

    async def fake_complete(*_args: object, inbox_id: object, **_kwargs: object) -> bool:
        completed.append(inbox_id)
        return True

    monkeypatch.setattr(monitor_worker, "claim_next_realtime_execution", fake_claim)
    monkeypatch.setattr(monitor_worker, "process_stored_realtime_fills", fake_process)
    monkeypatch.setattr(monitor_worker, "complete_realtime_execution", fake_complete)
    stop_event = asyncio.Event()
    stop_event.set()
    intake_closed_event = asyncio.Event()
    intake_closed_event.set()
    runtime = monitor_worker.WorkerRuntimeState(
        role="trading",
        capabilities=("trading",),
    )

    await monitor_worker.run_realtime_execution_loop(
        execution_queue=asyncio.Queue(maxsize=1),
        sessionmaker=object(),
        redis=object(),
        stop_event=stop_event,
        intake_closed_event=intake_closed_event,
        settings=SimpleNamespace(),
        price_cache=None,
        runtime=runtime,
    )

    assert processed == ["duplicate-fill"]
    assert completed == [inbox_id]


@pytest.mark.asyncio
async def test_realtime_worker_renews_until_ownership_is_lost(monkeypatch) -> None:
    stop = asyncio.Event()
    waiting, interrupted = asyncio.Event(), asyncio.Event()
    owners: list[str] = []
    released: list[str] = []
    queue: asyncio.Queue[monitor_worker.RealtimeExecutionWorkItem] = asyncio.Queue(maxsize=1)
    item = ClaimedRealtimeExecution(
        inbox_id=uuid4(),
        stored=StoredRealtimeFills(
            wallet_address="0xsource",
            fetched=0,
            inserted=0,
            duplicate=0,
            is_snapshot=True,
            latest_fill_time_ms=None,
            inserted_rows=[],
        ),
        attempt_count=1,
    )

    async def claim(*args, owner, **kwargs):
        if not owners:
            owners.append(owner)
            return item
        waiting.set()
        return None

    async def renew(*args, inbox_id, owner):
        assert inbox_id == item.inbox_id and owner == owners[0]
        return False

    async def retry(*args, owner, **kwargs):
        released.append(owner)
        stop.set()
        return False

    async def process(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()

    monkeypatch.setattr(monitor_worker, "claim_next_realtime_execution", claim)
    monkeypatch.setattr(monitor_worker, "renew_realtime_execution", renew)
    monkeypatch.setattr(monitor_worker, "process_stored_realtime_fills", process)
    monkeypatch.setattr(monitor_worker, "retry_realtime_execution", retry)
    async with asyncio.timeout(2):
        await monitor_worker.run_realtime_execution_loop(
            execution_queue=queue,
            sessionmaker=object(),
            redis=object(),
            stop_event=stop,
            intake_closed_event=stop,
            settings=SimpleNamespace(realtime_execution_claim_timeout_seconds=0.03),
            price_cache=None,
            runtime=monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
        )
    assert waiting.is_set() and interrupted.is_set()
    assert owners == released


@pytest.mark.asyncio
async def test_live_copy_work_loop_claims_processes_and_completes_durable_work(
    monkeypatch,
) -> None:
    work_id = uuid4()
    wallet_fill_id = uuid4()
    claimed_at = datetime(2026, 7, 19, 10, tzinfo=UTC)
    claimed = ClaimedLiveCopyWork(
        id=work_id,
        wallet_fill_id=wallet_fill_id,
        wallet_address="0xsource",
        source_fill_id="source-fill-1",
        origin=LIVE_COPY_ORIGIN_REALTIME,
        claimed_at=claimed_at,
        attempt_count=1,
    )
    claims = [claimed, None]
    processed: list[dict[str, object]] = []
    completed: list[dict[str, object]] = []

    async def fake_claim(*_args: object, **_kwargs: object):
        return claims.pop(0)

    async def fake_load(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(received_at=claimed_at)

    async def fake_process(*_args: object, **kwargs: object) -> CopyBatchResult:
        processed.append(kwargs)
        return CopyBatchResult(processed_fills=1)

    async def fake_complete(*_args: object, **kwargs: object) -> bool:
        completed.append(kwargs)
        return True

    async def fake_publish(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(monitor_worker, "claim_next_live_copy_work", fake_claim)
    monkeypatch.setattr(monitor_worker, "load_claimed_live_copy_wallet_fill", fake_load)
    monkeypatch.setattr(
        monitor_worker,
        "source_fill_from_wallet_fill",
        lambda _fill: {"id": "1"},
    )
    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", fake_process)
    monkeypatch.setattr(monitor_worker, "complete_live_copy_work", fake_complete)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)
    stop_event = asyncio.Event()
    stop_event.set()
    intake_closed_event = asyncio.Event()
    intake_closed_event.set()
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))

    await monitor_worker.run_live_copy_work_loop(
        work_queue=asyncio.Queue(maxsize=1),
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=stop_event,
        intake_closed_event=intake_closed_event,
        settings=SimpleNamespace(
            realtime_execution_claim_timeout_seconds=300,
            realtime_execution_retry_base_seconds=5,
        ),
        price_cache=None,
        runtime=runtime,
    )

    assert len(processed) == 1
    assert processed[0]["source_wallet"] == "0xsource"
    assert processed[0]["fills"] == [{"id": "1"}]
    assert processed[0]["origin"] == LIVE_COPY_ORIGIN_REALTIME
    assert processed[0]["realtime_observed_at"] == claimed_at
    assert processed[0]["execution_claimed_at"] == claimed_at
    assert completed == [{"work_id": work_id, "owner": f"{runtime.instance_id}:live-copy-work"}]


@pytest.mark.asyncio
async def test_live_copy_work_loop_retries_after_processing_failure(monkeypatch) -> None:
    work_id = uuid4()
    claimed = ClaimedLiveCopyWork(
        id=work_id,
        wallet_fill_id=uuid4(),
        wallet_address="0xsource",
        source_fill_id="source-fill-1",
        origin=LIVE_COPY_ORIGIN_REALTIME,
        claimed_at=datetime(2026, 7, 19, 10, tzinfo=UTC),
        attempt_count=2,
    )
    claims = [claimed, None]
    retries: list[dict[str, object]] = []

    async def fake_claim(*_args: object, **_kwargs: object):
        return claims.pop(0)

    async def fake_load(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(received_at=claimed.claimed_at)

    async def failing_process(*_args: object, **_kwargs: object) -> CopyBatchResult:
        raise RuntimeError("exchange temporarily unavailable")

    async def fake_retry(*_args: object, **kwargs: object) -> bool:
        retries.append(kwargs)
        return True

    async def fake_publish(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(monitor_worker, "claim_next_live_copy_work", fake_claim)
    monkeypatch.setattr(monitor_worker, "load_claimed_live_copy_wallet_fill", fake_load)
    monkeypatch.setattr(
        monitor_worker,
        "source_fill_from_wallet_fill",
        lambda _fill: {"id": "1"},
    )
    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", failing_process)
    monkeypatch.setattr(monitor_worker, "retry_live_copy_work", fake_retry)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)
    stop_event = asyncio.Event()
    stop_event.set()
    intake_closed_event = asyncio.Event()
    intake_closed_event.set()
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))

    await monitor_worker.run_live_copy_work_loop(
        work_queue=asyncio.Queue(maxsize=1),
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=stop_event,
        intake_closed_event=intake_closed_event,
        settings=SimpleNamespace(
            realtime_execution_claim_timeout_seconds=300,
            realtime_execution_retry_base_seconds=7,
        ),
        price_cache=None,
        runtime=runtime,
    )

    assert len(retries) == 1
    assert retries[0]["work_id"] == work_id
    assert retries[0]["owner"] == f"{runtime.instance_id}:live-copy-work"
    assert retries[0]["attempt_count"] == 2
    assert retries[0]["retry_base_seconds"] == 7
    assert isinstance(retries[0]["error"], RuntimeError)


@pytest.mark.asyncio
async def test_live_copy_work_loop_retries_deferred_processing_without_error_log(
    monkeypatch,
    caplog,
) -> None:
    work_id = uuid4()
    claimed = ClaimedLiveCopyWork(
        id=work_id,
        wallet_fill_id=uuid4(),
        wallet_address="0xsource",
        source_fill_id="source-fill-1",
        origin=LIVE_COPY_ORIGIN_REALTIME,
        claimed_at=datetime(2026, 7, 19, 10, tzinfo=UTC),
        attempt_count=3,
    )
    claims = [claimed, None]
    retries: list[dict[str, object]] = []
    events: list[dict[str, object]] = []

    async def fake_claim(*_args: object, **_kwargs: object):
        return claims.pop(0)

    async def fake_load(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(received_at=claimed.claimed_at)

    async def deferred_process(*_args: object, **_kwargs: object) -> CopyBatchResult:
        raise LiveCopyProcessingDeferred("live_reconciliation_deferred")

    async def fake_retry(*_args: object, **kwargs: object) -> bool:
        retries.append(kwargs)
        return True

    async def fake_complete(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("Deferred live-copy work must not complete its durable work row.")

    async def fake_publish(*_args: object, **kwargs: object) -> None:
        events.append(kwargs)

    monkeypatch.setattr(monitor_worker, "claim_next_live_copy_work", fake_claim)
    monkeypatch.setattr(monitor_worker, "load_claimed_live_copy_wallet_fill", fake_load)
    monkeypatch.setattr(
        monitor_worker,
        "source_fill_from_wallet_fill",
        lambda _fill: {"id": "1"},
    )
    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", deferred_process)
    monkeypatch.setattr(monitor_worker, "retry_live_copy_work", fake_retry)
    monkeypatch.setattr(monitor_worker, "complete_live_copy_work", fake_complete)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)
    stop_event = asyncio.Event()
    stop_event.set()
    intake_closed_event = asyncio.Event()
    intake_closed_event.set()
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))
    caplog.set_level(logging.INFO)

    await monitor_worker.run_live_copy_work_loop(
        work_queue=asyncio.Queue(maxsize=1),
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=stop_event,
        intake_closed_event=intake_closed_event,
        settings=SimpleNamespace(
            realtime_execution_claim_timeout_seconds=300,
            realtime_execution_retry_base_seconds=7,
        ),
        price_cache=None,
        runtime=runtime,
    )

    assert len(retries) == 1
    assert retries[0]["work_id"] == work_id
    assert retries[0]["owner"] == f"{runtime.instance_id}:live-copy-work"
    assert retries[0]["attempt_count"] == 3
    assert retries[0]["retry_base_seconds"] == 7
    assert isinstance(retries[0]["error"], LiveCopyProcessingDeferred)
    assert retries[0]["error"].reason == "live_reconciliation_deferred"
    assert events == [
        {
            "event_type": "live_copy_deferred",
            "channel": "events:system",
            "message": "Live copy work deferred and was scheduled for durable retry.",
            "payload": {
                "workId": str(work_id),
                "walletAddress": "0xsource",
                "sourceFillId": "source-fill-1",
                "reason": "live_reconciliation_deferred",
                "attemptCount": 3,
            },
            "severity": "warning",
        }
    ]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_realtime_execution_waits_for_intake_to_close_before_shutdown(
    monkeypatch,
) -> None:
    claim_count = 0
    idle_wait_timeouts: list[float] = []
    original_wait_for = asyncio.wait_for

    async def fake_claim(*_args: object, **_kwargs: object) -> None:
        nonlocal claim_count
        claim_count += 1
        return None

    async def record_idle_wait(awaitable, timeout: float):
        idle_wait_timeouts.append(timeout)
        return await original_wait_for(awaitable, timeout)

    monkeypatch.setattr(monitor_worker, "claim_next_realtime_execution", fake_claim)
    monkeypatch.setattr(monitor_worker.asyncio, "wait_for", record_idle_wait)
    stop_event = asyncio.Event()
    stop_event.set()
    intake_closed_event = asyncio.Event()
    execution_queue: asyncio.Queue[monitor_worker.RealtimeExecutionWorkItem] = asyncio.Queue(
        maxsize=1
    )
    runtime = monitor_worker.WorkerRuntimeState(
        role="trading",
        capabilities=("trading",),
    )
    task = asyncio.create_task(
        monitor_worker.run_realtime_execution_loop(
            execution_queue=execution_queue,
            sessionmaker=object(),
            redis=object(),
            stop_event=stop_event,
            intake_closed_event=intake_closed_event,
            settings=SimpleNamespace(),
            price_cache=None,
            runtime=runtime,
        )
    )
    await asyncio.sleep(0)

    assert task.done() is False
    assert claim_count == 1
    assert idle_wait_timeouts == [monitor_worker.DURABLE_QUEUE_POLL_FALLBACK_SECONDS]

    intake_closed_event.set()
    execution_queue.put_nowait(monitor_worker.RealtimeExecutionWorkItem(inbox_id="wake"))
    await original_wait_for(task, timeout=1)
    assert claim_count == 2


@pytest.mark.asyncio
async def test_live_copy_work_wakeup_uses_five_second_durable_poll_fallback(
    monkeypatch,
) -> None:
    claim_count = 0
    idle_wait_timeouts: list[float] = []
    original_wait_for = asyncio.wait_for

    async def fake_claim(*_args: object, **_kwargs: object) -> None:
        nonlocal claim_count
        claim_count += 1
        return None

    async def record_idle_wait(awaitable, timeout: float):
        idle_wait_timeouts.append(timeout)
        return await original_wait_for(awaitable, timeout)

    monkeypatch.setattr(monitor_worker, "claim_next_live_copy_work", fake_claim)
    monkeypatch.setattr(monitor_worker.asyncio, "wait_for", record_idle_wait)
    stop_event = asyncio.Event()
    intake_closed_event = asyncio.Event()
    work_queue: asyncio.Queue[monitor_worker.LiveCopyWorkWakeItem] = asyncio.Queue(maxsize=1)
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))
    task = asyncio.create_task(
        monitor_worker.run_live_copy_work_loop(
            work_queue=work_queue,
            sessionmaker=object(),
            redis=object(),
            stop_event=stop_event,
            intake_closed_event=intake_closed_event,
            settings=SimpleNamespace(),
            price_cache=None,
            runtime=runtime,
        )
    )
    await asyncio.sleep(0)

    assert task.done() is False
    assert claim_count == 1
    assert idle_wait_timeouts == [monitor_worker.DURABLE_QUEUE_POLL_FALLBACK_SECONDS]

    stop_event.set()
    intake_closed_event.set()
    work_queue.put_nowait(monitor_worker.LiveCopyWorkWakeItem(wallet_address="0xsource"))
    await original_wait_for(task, timeout=1)
    assert claim_count == 2


@pytest.mark.asyncio
async def test_trading_worker_registers_core_loops_with_supervisor(monkeypatch) -> None:
    supervised: list[str] = []
    stop_event = asyncio.Event()

    async def fake_publish(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_supervised(*, name: str, **_kwargs: object) -> None:
        supervised.append(name)
        stop_event.set()

    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish)
    monkeypatch.setattr(monitor_worker, "run_supervised_worker_loop", fake_supervised)

    settings = SimpleNamespace(
        worker_role="trading",
        hyperliquid_network="mainnet",
        max_realtime_wallets=10,
        paper_trading_enabled=False,
        paper_copy_enabled=False,
        live_trading_enabled=False,
        live_trading_reduce_only_when_stopped=False,
        worker_shutdown_drain_seconds=1,
        realtime_execution_queue_size=2,
    )
    runtime = monitor_worker.WorkerRuntimeState(
        role="trading",
        capabilities=("trading",),
        realtime_queue_capacity=2,
    )

    await monitor_worker.run_owned_monitor_services(
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=stop_event,
        settings=settings,
        runtime=runtime,
    )

    assert supervised == [
        "heartbeat",
        "realtime-execution",
        "live-copy-work",
        "realtime-subscription",
    ]


def fake_copy_resources() -> monitor_worker.CopyExecutionResources:
    return monitor_worker.CopyExecutionResources(
        info_client=SimpleNamespace(name="info"),  # type: ignore[arg-type]
        trading_client=SimpleNamespace(name="trading"),  # type: ignore[arg-type]
        allocation_cache=AllocationSnapshotCache(max_age_seconds=30),
        source_state_cache=SourceStateCache(max_age_seconds=15),
        lane_sync_tracker=LiveCopyLaneSyncTracker(),
    )


@pytest.mark.asyncio
async def test_copy_execution_resources_use_a_pooled_execution_priority_client() -> None:
    settings = Settings(_env_file=None, live_trading_enabled=False)
    resources = monitor_worker.build_copy_execution_resources(settings)
    try:
        assert resources.info_client.priority == "execution"
        assert resources.info_client._client is not None
        assert resources.trading_client is None
        assert resources.allocation_cache.max_age_seconds == (
            2 * settings.realtime_subscription_refresh_seconds
        )
        assert resources.source_state_cache is not None
        assert resources.source_state_cache.max_age_seconds == (
            settings.trading_copy_source_state_cache_max_age_seconds
        )
    finally:
        await resources.info_client.aclose()

    disabled = monitor_worker.build_copy_execution_resources(
        Settings(_env_file=None, trading_copy_source_state_cache_max_age_seconds=0)
    )
    await disabled.info_client.aclose()
    assert disabled.source_state_cache is None


@pytest.mark.asyncio
async def test_realtime_paper_copy_receives_the_shared_resources(monkeypatch) -> None:
    resources = fake_copy_resources()
    recovery = monitor_worker.CopyRecoveryRequests()
    received: list[dict[str, Any]] = []
    stored = StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=0,
        duplicate=1,
        is_snapshot=False,
        latest_fill_time_ms=1,
        inserted_rows=[],
        execution_rows=[{"coin": "HYPE", "externalFillId": "fill-1"}],
    )

    async def fake_paper(*_args: object, **kwargs: Any) -> CopyBatchResult:
        received.append(kwargs)
        return CopyBatchResult(pending_closes=2)

    async def fake_publish_batch(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(monitor_worker, "process_paper_copy_fills", fake_paper)
    monkeypatch.setattr(monitor_worker, "publish_event_batch", fake_publish_batch)

    await monitor_worker.process_stored_realtime_fills(
        stored,
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        settings=SimpleNamespace(
            live_trading_enabled=False,
            paper_trading_enabled=True,
            paper_copy_enabled=True,
        ),
        copy_resources=resources,
        paper_recovery_requests=recovery,
    )

    assert list(recovery.take()) == [stored.wallet_address]
    assert not recovery.take()
    assert received[0]["client"] is resources.info_client
    assert received[0]["allocation_cache"] is resources.allocation_cache
    assert received[0]["source_state_cache"] is resources.source_state_cache


@pytest.mark.asyncio
async def test_live_copy_work_receives_the_shared_resources(monkeypatch) -> None:
    resources = fake_copy_resources()
    claimed = ClaimedLiveCopyWork(
        id=uuid4(),
        wallet_fill_id=uuid4(),
        wallet_address="0xsource",
        source_fill_id="source-fill-1",
        origin=LIVE_COPY_ORIGIN_REALTIME,
        claimed_at=datetime(2026, 7, 19, 10, tzinfo=UTC),
        attempt_count=1,
    )
    claims: list[ClaimedLiveCopyWork | None] = [claimed, None]
    received: list[dict[str, Any]] = []

    async def fake_claim(*_args: object, **_kwargs: object):
        return claims.pop(0)

    async def fake_load(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(received_at=claimed.claimed_at)

    async def fake_process(*_args: object, **kwargs: Any) -> CopyBatchResult:
        received.append(kwargs)
        return CopyBatchResult()

    async def fake_complete(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(monitor_worker, "claim_next_live_copy_work", fake_claim)
    monkeypatch.setattr(monitor_worker, "load_claimed_live_copy_wallet_fill", fake_load)
    monkeypatch.setattr(monitor_worker, "source_fill_from_wallet_fill", lambda _fill: {})
    monkeypatch.setattr(monitor_worker, "process_live_copy_fills", fake_process)
    monkeypatch.setattr(monitor_worker, "complete_live_copy_work", fake_complete)
    stop_event = asyncio.Event()
    stop_event.set()
    intake_closed_event = asyncio.Event()
    intake_closed_event.set()

    await monitor_worker.run_live_copy_work_loop(
        work_queue=asyncio.Queue(maxsize=1),
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        stop_event=stop_event,
        intake_closed_event=intake_closed_event,
        settings=SimpleNamespace(
            realtime_execution_claim_timeout_seconds=300,
            realtime_execution_retry_base_seconds=5,
        ),
        price_cache=None,
        runtime=monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
        copy_resources=resources,
    )

    assert received[0]["client"] is resources.info_client
    assert received[0]["trading_client"] is resources.trading_client
    assert received[0]["allocation_cache"] is resources.allocation_cache
    assert received[0]["source_state_cache"] is resources.source_state_cache
    assert received[0]["lane_sync_tracker"] is resources.lane_sync_tracker


@pytest.mark.asyncio
async def test_realtime_wallet_refresh_stores_the_allocation_snapshot(monkeypatch) -> None:
    allocations = {
        "0xsource": SimpleNamespace(source_wallet="0xsource", active=True, has_realtime_slot=True)
    }
    allocation_cache: AllocationSnapshotCache[Any] = AllocationSnapshotCache(max_age_seconds=30)

    async def fake_refresh(*_args: object, **_kwargs: object):
        return allocations

    async def fake_accounts(*_args: object, **_kwargs: object) -> list[object]:
        return []

    async def fake_synchronize(*_args: object, **_kwargs: object) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(monitor_worker, "refresh_copy_allocations", fake_refresh)
    monkeypatch.setattr(monitor_worker, "load_live_accounts_for_source_copy", fake_accounts)
    monkeypatch.setattr(monitor_worker, "synchronize_live_copy_lanes", fake_synchronize)

    wallets = await monitor_worker.load_realtime_wallets(
        sessionmaker=dummy_sessionmaker,
        max_wallets=10,
        settings=SimpleNamespace(
            live_trading_enabled=False,
            paper_trading_enabled=True,
            paper_copy_enabled=True,
        ),
        allocation_cache=allocation_cache,
    )

    assert wallets == ["0xsource"]
    assert allocation_cache.fresh() is allocations


@pytest.mark.asyncio
async def test_live_owned_sources_without_a_slot_do_not_take_realtime_slots(monkeypatch) -> None:
    allocations = {
        "0xcandidate": SimpleNamespace(
            source_wallet="0xcandidate", active=True, has_realtime_slot=True
        ),
        "0xowned": SimpleNamespace(source_wallet="0xowned", active=False, has_realtime_slot=False),
    }

    async def fake_refresh(*_args: object, **_kwargs: object):
        return allocations

    async def fake_accounts(*_args: object, **_kwargs: object) -> list[object]:
        return []

    async def fake_synchronize(*_args: object, **_kwargs: object) -> set[tuple[str, str]]:
        return {("live", "0xowned")}

    monkeypatch.setattr(monitor_worker, "refresh_copy_allocations", fake_refresh)
    monkeypatch.setattr(monitor_worker, "load_live_accounts_for_source_copy", fake_accounts)
    monkeypatch.setattr(monitor_worker, "synchronize_live_copy_lanes", fake_synchronize)

    wallets = await monitor_worker.load_realtime_wallets(
        sessionmaker=dummy_sessionmaker,
        max_wallets=10,
        settings=SimpleNamespace(
            live_trading_enabled=True,
            live_copy_enabled=True,
            paper_trading_enabled=True,
            paper_copy_enabled=True,
        ),
    )

    assert wallets == ["0xcandidate"]


def realtime_loop_settings() -> SimpleNamespace:
    return SimpleNamespace(
        max_realtime_wallets=10,
        realtime_subscription_refresh_seconds=0.01,
        realtime_reconnect_seconds=0.01,
    )


def patch_realtime_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    events: list[dict[str, Any]],
) -> None:
    async def fake_persist(**_kwargs: object) -> None:
        return None

    async def fake_publish_event(_redis: object, **kwargs: Any) -> None:
        events.append(kwargs)

    monkeypatch.setattr(monitor_worker, "persist_realtime_subscription_runtime", fake_persist)
    monkeypatch.setattr(monitor_worker, "publish_event", fake_publish_event)


@pytest.mark.asyncio
async def test_realtime_wallet_changes_update_the_open_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_event = asyncio.Event()
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))
    wallet_sets = [
        ["0xkeep", "0xold"],
        # The same wallets in another order are no change.
        ["0xold", "0xkeep"],
        ["0xkeep", "0xnew"],
    ]
    loads = 0
    observed: dict[str, Any] = {}
    streams: list[UserFillsSubscriptions] = []
    filtered_by: list[tuple[str, ...]] = []
    events: list[dict[str, Any]] = []
    patch_realtime_side_effects(monkeypatch, events)

    async def fake_load_realtime_wallets(**_kwargs: object) -> list[str]:
        nonlocal loads
        loads += 1
        if loads > len(wallet_sets):
            observed["status"] = runtime.realtime_subscription_status
            observed["monitored"] = runtime.realtime_subscription_monitored_wallets
            stop_event.set()
        return wallet_sets[min(loads, len(wallet_sets)) - 1]

    async def fake_stream_user_fills(
        *,
        subscriptions: UserFillsSubscriptions,
        on_message: Any,
        on_subscribed: Any,
        **_kwargs: object,
    ) -> None:
        # Acknowledges every wallet it is asked to follow, like Hyperliquid.
        streams.append(subscriptions)
        acknowledged: set[str] = set()
        while True:
            subscriptions.changed.clear()
            acknowledged &= set(subscriptions.wallets)
            for wallet in subscriptions.wallets:
                if wallet not in acknowledged:
                    acknowledged.add(wallet)
                    await on_subscribed(wallet)
            await on_message({"channel": "userFills", "data": {"user": "0xold", "fills": []}})
            await subscriptions.changed.wait()

    async def fake_handle_websocket_message(
        _message: object,
        *,
        wallet_addresses: tuple[str, ...],
        **_kwargs: object,
    ) -> None:
        filtered_by.append(tuple(wallet_addresses))

    monkeypatch.setattr(monitor_worker, "load_realtime_wallets", fake_load_realtime_wallets)
    monkeypatch.setattr(monitor_worker, "stream_user_fills", fake_stream_user_fills)
    monkeypatch.setattr(monitor_worker, "handle_websocket_message", fake_handle_websocket_message)

    await asyncio.wait_for(
        monitor_worker.run_realtime_monitor_loop(
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            stop_event=stop_event,
            settings=realtime_loop_settings(),
            runtime=runtime,
        ),
        timeout=2,
    )

    assert len(streams) == 1
    assert streams[0].wallets == ("0xkeep", "0xnew")
    # Messages are filtered by the wallets followed when they arrive.
    assert filtered_by == [("0xkeep", "0xold"), ("0xkeep", "0xnew")]
    assert observed == {"status": "connected", "monitored": ("0xkeep", "0xnew")}
    assert [event["payload"] for event in events if "added" in event["payload"]] == [
        {"walletAddresses": ["0xkeep", "0xnew"], "added": ["0xnew"], "removed": ["0xold"]}
    ]
    assert runtime.realtime_subscription_status == "disconnected"


@pytest.mark.asyncio
async def test_realtime_subscription_closes_when_no_wallet_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_event = asyncio.Event()
    runtime = monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",))
    loads = 0
    cancelled: list[tuple[str, ...]] = []
    patch_realtime_side_effects(monkeypatch, [])

    async def fake_load_realtime_wallets(**_kwargs: object) -> list[str]:
        nonlocal loads
        loads += 1
        if loads == 1:
            return ["0xonly"]
        if loads == 3:
            stop_event.set()
        return []

    async def fake_stream_user_fills(
        *,
        subscriptions: UserFillsSubscriptions,
        on_subscribed: Any,
        **_kwargs: object,
    ) -> None:
        for wallet in subscriptions.wallets:
            await on_subscribed(wallet)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(subscriptions.wallets)
            raise

    monkeypatch.setattr(monitor_worker, "load_realtime_wallets", fake_load_realtime_wallets)
    monkeypatch.setattr(monitor_worker, "stream_user_fills", fake_stream_user_fills)

    await asyncio.wait_for(
        monitor_worker.run_realtime_monitor_loop(
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            stop_event=stop_event,
            settings=realtime_loop_settings(),
            runtime=runtime,
        ),
        timeout=2,
    )

    assert cancelled == [("0xonly",)]
    assert runtime.realtime_subscription_status == "idle"


@pytest.mark.asyncio
async def test_source_state_warmup_refreshes_only_active_sources(monkeypatch) -> None:
    resources = fake_copy_resources()
    resources.allocation_cache.store(
        {
            "0xactive": SimpleNamespace(active=True),  # type: ignore[dict-item]
            "0xdraining": SimpleNamespace(active=False),  # type: ignore[dict-item]
        },
        signature=frozenset({"0xactive"}),
    )
    warmed: list[set[str]] = []
    stop_event = asyncio.Event()

    async def fake_warm(*, source_wallets: set[str], **_kwargs: object) -> int:
        warmed.append(source_wallets)
        return 0

    async def stop_after_first_pass(event: asyncio.Event, _seconds: float) -> None:
        event.set()

    monkeypatch.setattr(monitor_worker, "warm_source_state_cache", fake_warm)
    monkeypatch.setattr(monitor_worker, "sleep_until_stop", stop_after_first_pass)

    await monitor_worker.run_source_state_warmup_loop(
        copy_resources=resources,
        stop_event=stop_event,
        settings=Settings(_env_file=None),
    )

    assert warmed == [{"0xactive"}]


@pytest.mark.asyncio
async def test_paper_risk_loop_runs_a_pass_and_stops(monkeypatch) -> None:
    passes: list[object] = []
    steps: list[str] = []
    stop_event = asyncio.Event()

    async def fake_record_copy_policy(_session: object, **_kwargs: object) -> None:
        steps.append("record policy")

    async def fake_pass(*_args: object, **kwargs: object):
        steps.append("risk pass")
        passes.append(kwargs["state"])
        return SimpleNamespace(liquidated=0, funding_payments=0, snapshots=1)

    async def fake_hard_stops(*_args: object, **_kwargs: object) -> int:
        steps.append("hard stops")
        return 0

    async def fake_time_limits(*_args: object, **_kwargs: object) -> int:
        steps.append("time limits")
        return 0

    async def stop_after_first_pass(event: asyncio.Event, _seconds: float) -> None:
        event.set()

    monkeypatch.setattr(monitor_worker, "record_copy_policy", fake_record_copy_policy)
    monkeypatch.setattr(monitor_worker, "run_paper_risk_once", fake_pass)
    monkeypatch.setattr(monitor_worker, "run_paper_hard_stops", fake_hard_stops)
    monkeypatch.setattr(monitor_worker, "run_paper_retained_source_time_limits", fake_time_limits)
    monkeypatch.setattr(monitor_worker, "sleep_until_stop", stop_after_first_pass)

    await monitor_worker.run_paper_risk_loop(
        sessionmaker=dummy_sessionmaker,
        stop_event=stop_event,
        settings=Settings(_env_file=None),
    )

    assert len(passes) == 1
    # Accounts move onto the running policy before each pass; experiment time
    # limits run after it.
    assert steps == ["record policy", "risk pass", "hard stops", "time limits"]


@pytest.mark.asyncio
async def test_a_failed_time_limit_pass_does_not_stop_the_risk_loop(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing_time_limits(*_args: object, **_kwargs: object) -> int:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        monitor_worker,
        "run_paper_retained_source_time_limits",
        failing_time_limits,
    )

    with caplog.at_level(logging.ERROR, logger=monitor_worker.logger.name):
        await monitor_worker.run_paper_time_limits_once(
            dummy_sessionmaker,
            client=object(),  # type: ignore[arg-type]
            settings=Settings(_env_file=None),
        )

    assert "paper time limit pass failed" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_copy_policy_record_does_not_stop_the_risk_pass(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing_record_copy_policy(_session: object, **_kwargs: object) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(monitor_worker, "record_copy_policy", failing_record_copy_policy)

    with caplog.at_level(logging.ERROR, logger=monitor_worker.logger.name):
        await monitor_worker.record_copy_policy_once(
            dummy_sessionmaker,
            settings=Settings(_env_file=None),
        )

    assert "copy policy record failed" in caplog.text


def test_paper_recovery_deadlines_are_bounded_and_new_signals_win(monkeypatch) -> None:
    now = 0.0
    monkeypatch.setattr(monitor_worker, "monotonic", lambda: now)
    requests = monitor_worker.CopyRecoveryRequests(capacity=2)
    requests.request(["A", "A", "b", "overflow"])
    assert requests.take() == {"a": (0, 0), "b": (0, 0)}
    for attempt, delay in enumerate((1, 2, 4)):
        requests.retry_later("a", attempt, busy=False)
        assert not requests.take()
        now += delay
        assert requests.take() == {"a": (now, attempt + 1)}
    requests.retry_later("a", 3, busy=False)
    now += 60
    assert not requests.take()
    requests.retry_later("b", 1, busy=False)
    requests.request(["B"])
    requests.retry_later("b", 2, busy=True)
    assert requests.take() == {"b": (now, 0)}


@pytest.mark.asyncio
@pytest.mark.parametrize("paper", [True, False])
async def test_only_paper_retries_pending_exits_between_periodic_sweeps(paper) -> None:
    requests = monitor_worker.CopyRecoveryRequests(retry_seconds=0.005)
    stop = asyncio.Event()
    calls = []

    async def recover(source):
        calls.append(source)
        if len(calls) == 3 or not paper:
            stop.set()
        return CopyBatchResult(pending_closes=int(len(calls) < 3))

    requests.request(["a"])
    await asyncio.wait_for(
        monitor_worker.run_copy_recovery_schedule(
            recover=recover,
            stop_event=stop,
            interval_seconds=60,
            recovery_requests=requests,
            retry_pending_exits=paper,
        ),
        timeout=2,
    )
    assert calls == ["a"] * (3 if paper else 1)
    if not paper:
        await asyncio.sleep(0.02)
    assert not requests.take()


@pytest.mark.asyncio
async def test_requested_sources_recover_right_away_and_lock_contention_retries() -> None:
    requests = monitor_worker.CopyRecoveryRequests(retry_seconds=0.01)
    stop_event = asyncio.Event()
    calls: list[str | None] = []
    contended = {"0xbusy"}

    async def recover(source_wallet: str | None) -> CopyBatchResult | None:
        calls.append(source_wallet)
        if source_wallet in contended:
            contended.discard(source_wallet)
            return None
        if calls.count("0xbusy") == 2:
            stop_event.set()
        return CopyBatchResult()

    requests.request(["0xBusy", "0xexit"])
    await asyncio.wait_for(
        monitor_worker.run_copy_recovery_schedule(
            recover=recover,
            stop_event=stop_event,
            interval_seconds=60,
            recovery_requests=requests,
        ),
        timeout=2,
    )

    # Both requests ran without waiting for the full pass, and the source that
    # met the job lock ran again shortly after.
    assert calls == ["0xbusy", "0xexit", "0xbusy"]


@pytest.mark.asyncio
async def test_exit_watch_catches_up_exits_of_sources_without_a_slot_and_requests_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allocation_cache: AllocationSnapshotCache[Any] = AllocationSnapshotCache(max_age_seconds=30)
    allocation_cache.store(
        {
            "0xslot": SimpleNamespace(has_realtime_slot=True),
            "0xretained": SimpleNamespace(has_realtime_slot=False),
        },
        signature=frozenset(),
    )
    excluded: list[set[str]] = []
    caught_up: list[str] = []
    persisted: list[tuple[tuple[str, ...], float]] = []

    async def fake_markets(_session: object, *, excluded_sources: set[str]) -> dict:
        excluded.append(set(excluded_sources))
        return {"0xretained": {"BTC"}}

    async def fake_catch_up(_session: object, *, wallet_address: str, **_kwargs: object):
        caught_up.append(wallet_address)
        return FillCatchUpResult(status="imported", inserted=0)

    async def fake_mark_state(
        _session: object,
        *,
        watched_wallets: tuple[str, ...],
        poll_interval_seconds: float,
        **_kwargs: object,
    ) -> None:
        persisted.append((watched_wallets, poll_interval_seconds))

    class FakeClient:
        async def clearinghouse_state(self, *, user: str, dex: str | None = None) -> dict:
            return {"assetPositions": []}

    monkeypatch.setattr(monitor_worker, "load_exit_watch_markets", fake_markets)
    monkeypatch.setattr(monitor_worker, "catch_up_fills_since_last_poll", fake_catch_up)
    monkeypatch.setattr(monitor_worker, "mark_exit_watch_state", fake_mark_state)
    state = monitor_worker.ExitWatchState()
    paper_requests = monitor_worker.CopyRecoveryRequests()
    live_requests = monitor_worker.CopyRecoveryRequests()

    async def run_once() -> None:
        await monitor_worker.run_copy_exit_watch_once(
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            settings=Settings(_env_file=None),
            client=FakeClient(),  # type: ignore[arg-type]
            state=state,
            allocation_cache=allocation_cache,
            runtime=monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
            recovery_requests=(paper_requests, live_requests),
        )

    await run_once()
    # The source is flat and was already caught up, so a second pass does nothing.
    await run_once()

    assert excluded == [{"0xslot"}, {"0xslot"}]
    assert caught_up == ["0xretained"]
    assert list(paper_requests.take()) == ["0xretained"]
    assert list(live_requests.take()) == ["0xretained"]
    # One poll a pass fits the budget share, so the configured interval stands.
    assert persisted == [(("0xretained",), 5.0), (("0xretained",), 5.0)]
    assert {
        source: observation.positions for source, observation in state.observations.items()
    } == {"0xretained": {"BTC": None}}


class ExitWatchHarness:
    """One retained source that held 10 BTC at the last look and holds 4 now."""

    SEEN_AT_MS = 1_780_000_000_000
    SOURCE = "0xretained"

    def __init__(self, monkeypatch: pytest.MonkeyPatch, results: list[Any]) -> None:
        self.results = iter(results)
        self.caught_up = 0
        self.excluded: list[set[str]] = []
        self.events: list[str] = []
        self.now = 0.0
        self.allocation_cache: AllocationSnapshotCache[Any] = AllocationSnapshotCache(
            max_age_seconds=30, clock=lambda: self.now
        )
        self.state = monitor_worker.ExitWatchState(
            observations={
                self.SOURCE: SourceObservation(
                    positions={"BTC": WatchedPosition(side="long", size=Decimal("10"))},
                    observed_at_ms=self.SEEN_AT_MS,
                )
            }
        )
        self.requests = monitor_worker.CopyRecoveryRequests()
        monkeypatch.setattr(monitor_worker, "load_exit_watch_markets", self.markets)
        monkeypatch.setattr(monitor_worker, "catch_up_fills_since_last_poll", self.catch_up)
        monkeypatch.setattr(monitor_worker, "mark_exit_watch_state", self.mark_state)
        monkeypatch.setattr(monitor_worker, "publish_event", self.publish)

    def store_slots(self) -> None:
        self.allocation_cache.store(
            {
                "0xslot": SimpleNamespace(has_realtime_slot=True),
                self.SOURCE: SimpleNamespace(has_realtime_slot=False),
            },
            signature=frozenset(),
        )

    async def markets(self, _session: object, *, excluded_sources: set[str]) -> dict:
        self.excluded.append(set(excluded_sources))
        return {self.SOURCE: {"BTC"}}

    async def catch_up(self, _session: object, **_kwargs: object) -> FillCatchUpResult:
        self.caught_up += 1
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result

    async def mark_state(self, _session: object, **_kwargs: object) -> None:
        return None

    async def publish(self, _redis: object, *, message: str, **_kwargs: object) -> None:
        self.events.append(message)

    async def clearinghouse_state(self, *, user: str, dex: str | None = None) -> dict:
        return {
            "assetPositions": [{"position": {"coin": "BTC", "szi": "4"}}],
            "time": self.SEEN_AT_MS + 5_000,
        }

    async def run_once(self) -> Any:
        return await monitor_worker.run_copy_exit_watch_once(
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            settings=Settings(_env_file=None),
            client=self,  # type: ignore[arg-type]
            state=self.state,
            allocation_cache=self.allocation_cache,
            runtime=monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
            recovery_requests=(self.requests,),
        )

    def recorded_size(self) -> Decimal:
        position = self.state.observations[self.SOURCE].positions["BTC"]
        assert position is not None
        return position.size


def imported(*, inserted: int, latest_ms: int | None, complete: bool = True) -> FillCatchUpResult:
    return FillCatchUpResult(
        status="imported",
        inserted=inserted,
        history_complete=complete,
        latest_fill_time_ms=latest_ms,
    )


@pytest.mark.asyncio
async def test_exit_watch_keeps_an_exit_until_its_fills_arrive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = ExitWatchHarness.SEEN_AT_MS
    harness = ExitWatchHarness(
        monkeypatch,
        [
            # The fetch stores older fills; the fill of the exit is not out yet.
            imported(inserted=2, latest_ms=seen - 60_000),
            RuntimeError("timeout"),
            imported(inserted=0, latest_ms=seen + 2_000, complete=False),
            imported(inserted=1, latest_ms=seen + 2_000),
        ],
    )
    harness.store_slots()

    await harness.run_once()
    # Recovery still runs: it closes the copies of a source that went flat.
    assert list(harness.requests.take()) == [harness.SOURCE]
    assert harness.recorded_size() == Decimal("10")

    await harness.run_once()
    assert not harness.requests.take()
    assert harness.recorded_size() == Decimal("10")

    # A fetch cut off at its page limit continues on the next pass.
    await harness.run_once()
    assert list(harness.requests.take()) == [harness.SOURCE]
    assert harness.recorded_size() == Decimal("10")

    await harness.run_once()
    assert list(harness.requests.take()) == [harness.SOURCE]
    assert harness.recorded_size() == Decimal("4")
    assert harness.caught_up == 4
    assert [event.split(" for ")[0] for event in harness.events] == [
        "Exit watch fetched 2 fills",
        "Exit watch fetched 1 fills",
    ]


@pytest.mark.asyncio
async def test_exit_watch_gives_up_on_fills_that_never_arrive(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = ExitWatchHarness(
        monkeypatch,
        [imported(inserted=0, latest_ms=None) for _ in range(3)],
    )
    harness.store_slots()

    with caplog.at_level(logging.WARNING):
        await harness.run_once()
        await harness.run_once()
        assert harness.recorded_size() == Decimal("10")
        await harness.run_once()
        # The exit is recorded, so a fourth pass has nothing to fetch.
        await harness.run_once()

    assert harness.recorded_size() == Decimal("4")
    assert harness.caught_up == 3
    assert caplog.text.count("exit watch found no fill for the exit") == 1


@pytest.mark.asyncio
async def test_exit_watch_says_when_a_source_has_no_fill_history_to_continue(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = ExitWatchHarness(monkeypatch, [FillCatchUpResult(status="never_polled")])
    harness.store_slots()

    with caplog.at_level(logging.WARNING):
        await harness.run_once()

    assert harness.recorded_size() == Decimal("4")
    assert list(harness.requests.take()) == [harness.SOURCE]
    assert "exit watch cannot fetch fills wallet=0xretained status=never_polled" in caplog.text


@pytest.mark.asyncio
async def test_exit_watch_follows_every_source_while_the_slots_are_overdue(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = ExitWatchHarness.SEEN_AT_MS
    harness = ExitWatchHarness(
        monkeypatch,
        [imported(inserted=1, latest_ms=seen + 2_000)],
    )

    with caplog.at_level(logging.INFO, logger=monitor_worker.logger.name):
        # Right after the start the first slots are still on their way.
        assert await harness.run_once() is None
        harness.store_slots()
        await harness.run_once()
        # The realtime loop stalls: no source is known to hold a slot any more.
        harness.now = 31
        await harness.run_once()
        await harness.run_once()
        harness.store_slots()
        await harness.run_once()

    assert harness.excluded == [{"0xslot"}, set(), set(), {"0xslot"}]
    assert caplog.text.count("exit watch follows every source with open copies") == 1
    assert caplog.text.count("exit watch follows the sources without a realtime slot again") == 1
    assert (
        harness.events.count(
            "Realtime slots are overdue; the exit watch follows every source with open copies."
        )
        == 1
    )


@pytest.mark.asyncio
async def test_exit_watch_does_not_wait_forever_for_slots_that_never_come(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = ExitWatchHarness.SEEN_AT_MS
    harness = ExitWatchHarness(monkeypatch, [imported(inserted=1, latest_ms=seen + 2_000)])

    harness.now = 31
    watch_pass = await harness.run_once()

    assert watch_pass is not None
    assert harness.excluded == [set()]
    assert harness.recorded_size() == Decimal("4")


@pytest.mark.asyncio
async def test_exit_watch_loop_slows_down_when_it_watches_more_than_its_budget_share(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop_event = asyncio.Event()
    passes = iter([40, 40, 1])
    sleeps: list[float] = []

    async def fake_once(**_kwargs: object) -> Any:
        return SimpleNamespace(poll_requests=next(passes))

    async def fake_sleep(_stop_event: asyncio.Event, seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            stop_event.set()

    class FakeInfoClient:
        def __init__(self, _settings: object, *, priority: str) -> None:
            assert priority == "exit"

        async def __aenter__(self) -> FakeInfoClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(monitor_worker, "run_copy_exit_watch_once", fake_once)
    monkeypatch.setattr(monitor_worker, "sleep_until_stop", fake_sleep)
    monkeypatch.setattr(monitor_worker, "HyperliquidClient", FakeInfoClient)
    settings = Settings(
        _env_file=None,
        hyperliquid_info_shared_budget_enabled=True,
        hyperliquid_info_shared_weight_per_minute=1100,
        trading_copy_exit_watch_seconds=5,
        trading_copy_exit_watch_max_budget_share=0.25,
    )

    with caplog.at_level(logging.INFO, logger=monitor_worker.logger.name):
        await monitor_worker.run_copy_exit_watch_loop(
            sessionmaker=dummy_sessionmaker,
            redis=object(),
            stop_event=stop_event,
            settings=settings,
            copy_resources=SimpleNamespace(allocation_cache=None),  # type: ignore[arg-type]
            runtime=monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
            recovery_requests=(),
        )

    # 40 polls of weight 2 against a quarter of 1100 a minute fit every 17.5 seconds.
    assert sleeps == [pytest.approx(17.45, abs=0.01), pytest.approx(17.45, abs=0.01), 5.0]
    # The interval is logged when it changes, not on every pass.
    assert caplog.text.count("exit watch interval") == 2


@pytest.mark.asyncio
async def test_exit_watch_waits_for_the_allocation_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_markets(*_args: object, **_kwargs: object) -> dict:
        raise AssertionError("the watch must not run without allocation slots")

    monkeypatch.setattr(monitor_worker, "load_exit_watch_markets", fail_markets)

    result = await monitor_worker.run_copy_exit_watch_once(
        sessionmaker=dummy_sessionmaker,
        redis=object(),
        settings=SimpleNamespace(),
        client=object(),  # type: ignore[arg-type]
        state=monitor_worker.ExitWatchState(),
        allocation_cache=AllocationSnapshotCache(max_age_seconds=30),
        runtime=monitor_worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
        recovery_requests=(),
    )

    assert result is None
