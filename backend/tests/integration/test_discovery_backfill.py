"""Discovery candidate backfill: equity precheck and fill paging on a real database."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    DiscoveryImportRun,
    DiscoveryWalletCandidate,
    WalletFill,
    WatchedWallet,
)
from app.schemas.fill import WalletFillImportRequest
from app.schemas.wallet import WalletUpdate
from app.services import discovery_service
from app.services.analytics_service import load_discovery_sources
from app.services.discovery_service import (
    DiscoverySourceResult,
    DiscoverySourceUnavailableError,
    backfill_discovery_candidates,
    count_unbackfilled_accepted_candidates,
    load_candidate_trade_metrics,
    load_discovery_start_plan,
    promote_discovery_candidates,
    run_discovery_import,
)
from app.services.fill_import_service import import_address_fills
from app.services.pool_fill_import_service import load_due_pool_fill_targets
from app.services.wallet_equity_service import equity_metrics_from_portfolio
from app.services.wallet_score_service import (
    copy_size_metrics,
    cost_coverage_ratio,
    load_wallet_score_metrics,
)
from app.services.wallet_service import update_wallet

pytestmark = pytest.mark.integration

DAY_MS = 86_400_000
DRAWDOWN_WALLET = "0x" + "d" * 40
LOSING_WALLET = "0x" + "e" * 40
HEALTHY_WALLET = "0x" + "f" * 40


def curve(values: list[tuple[str, str]]) -> list[Any]:
    """Daily perp portfolio history ending now, from (account value, cumulative PnL)."""

    end_ms = int(datetime.now(UTC).timestamp() * 1000)
    start_ms = end_ms - (len(values) - 1) * DAY_MS
    points = [(start_ms + index * DAY_MS, value, pnl) for index, (value, pnl) in enumerate(values)]
    return [
        [
            "perpMonth",
            {
                "accountValueHistory": [[time_ms, value] for time_ms, value, _ in points],
                "pnlHistory": [[time_ms, pnl] for time_ms, _, pnl in points],
                "vlm": "0",
            },
        ]
    ]


PORTFOLIOS = {
    # 2000 to 1000 is a 50% drawdown, past the 40% discovery limit.
    DRAWDOWN_WALLET: curve([("2000", "0"), ("2000", "0"), ("1000", "-1000"), ("1100", "-900")]),
    # A steady loss with a small drawdown: rejected only for its negative return.
    LOSING_WALLET: curve([("2000", "0"), ("1960", "-40"), ("1920", "-80"), ("1900", "-100")]),
    HEALTHY_WALLET: curve([("2000", "0"), ("2050", "50"), ("2100", "100"), ("2150", "150")]),
}


def hyperliquid_fill(tid: int, time_ms: int) -> dict[str, Any]:
    return {
        "coin": "BTC",
        "px": "100",
        "sz": "1",
        "side": "B",
        "time": time_ms,
        "startPosition": "0",
        "dir": "Open Long",
        "closedPnl": "0",
        "hash": f"0x{tid:064x}",
        "oid": tid,
        "crossed": True,
        "fee": "0.01",
        "tid": tid,
        "feeToken": "USDC",
    }


class FakeHyperliquidClient:
    instances: list[FakeHyperliquidClient] = []

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.portfolio_requests: list[str] = []
        self.fill_requests: list[tuple[str, int]] = []
        FakeHyperliquidClient.instances.append(self)

    async def __aenter__(self) -> FakeHyperliquidClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def portfolio(self, *, user: str) -> list[Any]:
        self.portfolio_requests.append(user)
        return PORTFOLIOS[user]

    async def user_fills_by_time(self, *, user: str, start_time_ms: int, **_: object) -> list:
        self.fill_requests.append((user, start_time_ms))
        return []


def settings() -> Settings:
    return Settings(
        _env_file=None,
        scoring_equity_min_points=3,
        scoring_equity_min_coverage_days=2,
        scoring_equity_min_account_value_usd=Decimal("10"),
        fill_import_storage_guard_enabled=False,
    )


@pytest.mark.asyncio
async def test_candidates_failing_the_equity_curve_never_fetch_fills(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FakeHyperliquidClient)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                DiscoveryWalletCandidate(
                    wallet_address=address,
                    source="test",
                    status="accepted",
                    backfill_status="not_started",
                )
                for address in (DRAWDOWN_WALLET, LOSING_WALLET, HEALTHY_WALLET)
            ]
        )
        await session.commit()

        result = await backfill_discovery_candidates(
            session,
            source=None,
            limit=10,
            retry_failed=False,
            settings=settings(),
        )
        candidates = {
            candidate.wallet_address: candidate
            for candidate in (await session.scalars(select(DiscoveryWalletCandidate))).all()
        }

    [client] = FakeHyperliquidClient.instances
    fetched_fills_for = {user for user, _ in client.fill_requests}
    assert sorted(client.portfolio_requests) == sorted(PORTFOLIOS)
    assert fetched_fills_for == {HEALTHY_WALLET}
    assert result.reject_reasons["max_drawdown_too_high"] == 1
    assert result.reject_reasons["equity_return_not_positive"] == 1
    assert candidates[DRAWDOWN_WALLET].fail_reason == "max_drawdown_too_high"
    assert candidates[DRAWDOWN_WALLET].max_drawdown_pct == Decimal("0.500000")
    assert candidates[DRAWDOWN_WALLET].backfill_fetched_count == 0
    assert candidates[LOSING_WALLET].fail_reason == "equity_return_not_positive"
    # The healthy wallet passed the curve and was judged on its fills (none here).
    assert candidates[HEALTHY_WALLET].fail_reason == "no_perp_fills"


SMALL_WALLET = "0x" + "7" * 40
UNIFIED_WALLET = "0x" + "8" * 40
KNOWN_SIZE_WALLET = "0x" + "9" * 40
NEW_WALLET = "0x" + "6" * 40


def with_total_value(portfolio: list[Any], value: str) -> list[Any]:
    """Adds the latest value of the whole account, spot included."""

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    total = {"accountValueHistory": [[now_ms, value]], "pnlHistory": [[now_ms, "0"]], "vlm": "0"}
    return [*portfolio, ["week", total]]


@pytest.mark.asyncio
async def test_account_size_is_judged_on_the_curve_when_the_source_gave_none(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy = PORTFOLIOS[HEALTHY_WALLET]
    # The unified account moved its collateral to spot, so its perp value is zero.
    moved = curve([("2000", "0"), ("2050", "50"), ("2100", "100"), ("0", "100")])
    monkeypatch.setitem(PORTFOLIOS, SMALL_WALLET, with_total_value(healthy, "999"))
    monkeypatch.setitem(PORTFOLIOS, UNIFIED_WALLET, with_total_value(moved, "1500"))
    monkeypatch.setitem(PORTFOLIOS, KNOWN_SIZE_WALLET, with_total_value(healthy, "999"))
    # Too short a history for a return, but the balance is still known.
    monkeypatch.setitem(PORTFOLIOS, NEW_WALLET, curve([("500", "0"), ("510", "10")]))
    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FakeHyperliquidClient)
    source_values = {
        SMALL_WALLET: None,
        NEW_WALLET: None,
        UNIFIED_WALLET: None,
        KNOWN_SIZE_WALLET: Decimal("5000"),
    }
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                DiscoveryWalletCandidate(
                    wallet_address=address,
                    source="test",
                    source_account_value_usd=value,
                    status="accepted",
                    backfill_status="not_started",
                )
                for address, value in source_values.items()
            ]
        )
        await session.commit()

        await backfill_discovery_candidates(
            session,
            source=None,
            limit=10,
            retry_failed=False,
            settings=settings().model_copy(
                update={"discovery_prefilter_min_account_value_usd": Decimal("1000")}
            ),
        )
        candidates = {
            candidate.wallet_address: candidate
            for candidate in await session.scalars(select(DiscoveryWalletCandidate))
        }

    [client] = FakeHyperliquidClient.instances
    assert {user for user, _ in client.fill_requests} == {UNIFIED_WALLET, KNOWN_SIZE_WALLET}
    assert candidates[SMALL_WALLET].fail_reason == "account_value_too_small"
    assert candidates[SMALL_WALLET].account_value == Decimal("999.00")
    assert candidates[NEW_WALLET].fail_reason == "account_value_too_small"
    assert candidates[NEW_WALLET].account_value == Decimal("510.00")
    assert candidates[UNIFIED_WALLET].account_value == Decimal("1500.00")
    # The prefilter already judged the value the source gave.
    assert candidates[KNOWN_SIZE_WALLET].account_value == Decimal("5000")


@pytest.mark.parametrize(
    ("last_status", "hours_ago", "named", "read"),
    [
        ("succeeded", 19, False, False),
        ("succeeded", 21, False, True),
        # A failed read is tried again in the next import.
        ("failed", 1, False, True),
        # A run that names the source always reads it.
        ("succeeded", 1, True, True),
    ],
)
@pytest.mark.asyncio
async def test_scheduled_import_waits_for_the_interval_of_a_source(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    last_status: str,
    hours_ago: int,
    named: bool,
    read: bool,
) -> None:
    fetched: list[str] = []

    async def fetch(source: str, **_: object) -> DiscoverySourceResult:
        fetched.append(source)
        return DiscoverySourceResult(
            fetched=0, skipped=0, skip_reasons={}, candidates=[], metadata={}
        )

    monkeypatch.setattr(discovery_service, "fetch_discovery_source", fetch)
    sources = ["hyperliquid_leaderboard_screen", "hyperliquid_builder_fills"]
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                DiscoveryImportRun(
                    id=uuid4(),
                    source=source,
                    status=last_status,
                    requested_limit=1,
                    started_at=datetime.now(UTC) - timedelta(hours=hours_ago),
                )
                for source in sources
            ]
        )
        await session.commit()

        response = await run_discovery_import(
            session,
            sources=sources if named else None,
            settings=settings().model_copy(
                update={
                    "discovery_default_sources": sources,
                    "discovery_import_source_min_interval_hours": {"hyperliquid_builder_fills": 20},
                }
            ),
        )

    assert fetched == (sources if read else sources[:1])
    assert response.requested_sources == fetched


@pytest.mark.parametrize(
    ("runs", "due", "next_import_in_hours"),
    [
        # Hours since the read and its status, per source. None: never read.
        pytest.param(
            {"screen": (2, "succeeded"), "vault": (1, "succeeded"), "apps": (2, "succeeded")},
            [],
            4,
            id="all-read-recently",
        ),
        pytest.param(
            {"screen": (2, "succeeded"), "vault": None, "apps": (2, "succeeded")},
            ["vault"],
            4,
            id="a-new-source-is-read-at-once",
        ),
        pytest.param(
            {"screen": (2, "succeeded"), "vault": (2, "failed"), "apps": (2, "failed")},
            [],
            4,
            id="a-failed-read-waits-for-the-next-import",
        ),
        pytest.param(
            {"screen": (7, "succeeded"), "vault": (7, "failed"), "apps": (7, "succeeded")},
            ["screen", "vault"],
            None,
            id="only-a-source-with-its-own-interval-waits",
        ),
        pytest.param(
            {"screen": (1, "succeeded"), "vault": (1, "succeeded"), "apps": (21, "succeeded")},
            ["apps"],
            5,
            id="a-due-source-does-not-pull-the-others-along",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_restart_reads_only_the_sources_not_tried_within_the_interval(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    runs: dict[str, tuple[int, str] | None],
    due: list[str],
    next_import_in_hours: int | None,
) -> None:
    names = {
        "screen": "hyperliquid_leaderboard_screen",
        "vault": "hyperliquid_vault_leaders",
        "apps": "hyperliquid_builder_fills",
    }
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        for key, run in runs.items():
            # An older read never counts as the latest one.
            for hours_ago, status in [(50, "succeeded"), run] if run else []:
                session.add(
                    DiscoveryImportRun(
                        id=uuid4(),
                        source=names[key],
                        status=status,
                        requested_limit=1,
                        started_at=now - timedelta(hours=hours_ago),
                    )
                )
        await session.commit()

        plan = await load_discovery_start_plan(
            session,
            settings=settings().model_copy(
                update={
                    "discovery_default_sources": list(names.values()),
                    "discovery_import_interval_seconds": 6 * 3600,
                    "discovery_import_source_min_interval_hours": {names["apps"]: 20},
                }
            ),
        )

    assert plan.sources == [names[key] for key in due]
    assert plan.unfinished_candidates == 0
    if next_import_in_hours is None:
        assert plan.next_import_at is None
    else:
        assert plan.next_import_at == now + timedelta(hours=next_import_in_hours)


@pytest.mark.asyncio
async def test_a_check_cut_off_by_a_restart_is_done_again(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(source: str, **_: object) -> DiscoverySourceResult:
        raise AssertionError(f"read {source}")

    monkeypatch.setattr(discovery_service, "fetch_discovery_source", fetch)
    monkeypatch.setitem(PORTFOLIOS, SMALL_WALLET, PORTFOLIOS[LOSING_WALLET])
    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FakeHyperliquidClient)
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                DiscoveryWalletCandidate(
                    wallet_address=address,
                    source="test",
                    status=status,
                    backfill_status=backfill_status,
                    updated_at=now - age,
                )
                for address, status, backfill_status, age in [
                    (LOSING_WALLET, "accepted", "running", timedelta(hours=2)),
                    # Another process may still be checking this one.
                    (HEALTHY_WALLET, "accepted", "running", timedelta(minutes=30)),
                    (SMALL_WALLET, "discovered", "not_started", timedelta(hours=2)),
                    (DRAWDOWN_WALLET, "rejected", "not_started", timedelta(hours=2)),
                ]
            ]
        )
        await session.commit()

        before = await load_discovery_start_plan(session, settings=settings())
        response = await run_discovery_import(session, sources=[], settings=settings())
        after = await load_discovery_start_plan(session, settings=settings())
        states = {
            candidate.wallet_address: candidate.backfill_status
            for candidate in await session.scalars(select(DiscoveryWalletCandidate))
        }

    assert response.requested_sources == []
    assert (before.unfinished_candidates, after.unfinished_candidates) == (2, 0)
    assert states == {
        LOSING_WALLET: "succeeded",
        HEALTHY_WALLET: "running",
        SMALL_WALLET: "succeeded",
        DRAWDOWN_WALLET: "not_started",
    }


@pytest.mark.asyncio
async def test_a_cut_off_check_is_taken_over_by_one_run_only(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left_for_others: list[int] = []

    class WatchedClient(FakeHyperliquidClient):
        async def portfolio(self, *, user: str) -> list[Any]:
            async with integration_sessionmaker() as other:
                left_for_others.append(await count_unbackfilled_accepted_candidates(other))
            return await super().portfolio(user=user)

    monkeypatch.setattr(discovery_service, "HyperliquidClient", WatchedClient)
    async with integration_sessionmaker() as session:
        session.add(
            DiscoveryWalletCandidate(
                wallet_address=LOSING_WALLET,
                source="test",
                status="accepted",
                backfill_status="running",
                updated_at=datetime.now(UTC) - timedelta(days=2),
            )
        )
        await session.commit()

        assert await count_unbackfilled_accepted_candidates(session) == 1
        await backfill_discovery_candidates(
            session, source=None, limit=10, retry_failed=False, settings=settings()
        )

    assert left_for_others == [0]


@pytest.mark.asyncio
async def test_sources_are_judged_by_the_wallets_that_last_in_the_pool(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    # Source, days since admission, days in the pool (None: still there).
    stays: list[tuple[str, int, int | None]] = [
        ("few", 30, 8),
        ("few", 30, 6),
        ("few", 8, None),
        ("few", 2, None),
        ("few", 2, 1),
        ("many", 30, 1),
        ("many", 30, 2),
        ("many", 30, 3),
        ("many", 30, 4),
        ("many", 30, 5),
        ("many", 30, 6),
    ]
    async with integration_sessionmaker() as session:
        for index, (source, admitted_days_ago, days_in_pool) in enumerate(stays):
            address = f"0x{index:040x}"
            admitted_at = now - timedelta(days=admitted_days_ago)
            session.add(
                WatchedWallet(
                    address=address,
                    label=address,
                    archived_at=(
                        None if days_in_pool is None else admitted_at + timedelta(days=days_in_pool)
                    ),
                )
            )
            session.add(
                DiscoveryWalletCandidate(
                    wallet_address=address,
                    source=source,
                    status="promoted",
                    backfill_status="succeeded",
                    # A cut off backfill ends long before the admission.
                    last_backfilled_at=admitted_at - timedelta(days=40),
                    promoted_at=admitted_at,
                )
            )
        # Rejected, and promoted but no longer known to the pool: neither lasted.
        for index, status in enumerate(("rejected", "promoted"), start=100):
            session.add(
                DiscoveryWalletCandidate(
                    wallet_address=f"0x{index:040x}",
                    source="few",
                    status=status,
                    backfill_status="succeeded",
                    promoted_at=now - timedelta(days=30) if status == "promoted" else None,
                )
            )
        await session.commit()

        rows = await load_discovery_sources(session)

    # The source with fewer admitted wallets comes first, because more of them lasted.
    assert [
        (row.source, row.backfill_succeeded, row.promoted, row.durable, row.undecided)
        for row in rows
    ] == [("few", 7, 6, 2, 1), ("many", 6, 6, 0, 0)]


@pytest.mark.asyncio
async def test_a_manual_promotion_starts_the_stay_in_the_pool(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add(
            DiscoveryWalletCandidate(
                wallet_address=HEALTHY_WALLET,
                source="test",
                status="accepted",
                backfill_status="succeeded",
                last_backfilled_at=now - timedelta(days=30),
            )
        )
        await session.commit()

        await promote_discovery_candidates(
            session, source=None, limit=10, require_backfill=True, settings=settings()
        )
        [row] = await load_discovery_sources(session)

    assert (row.promoted, row.durable, row.undecided) == (1, 0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("archived_days_ago", "expected"),
    [
        pytest.param(39, (1, 0, 1), id="archived-time-does-not-count"),
        pytest.param(None, (1, 1, 0), id="never-left-the-pool"),
    ],
)
async def test_enabling_a_wallet_by_hand_restarts_its_stay_only_from_the_archive(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    archived_days_ago: int | None,
    expected: tuple[int, int, int],
) -> None:
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                DiscoveryWalletCandidate(
                    wallet_address=HEALTHY_WALLET,
                    source="test",
                    status="promoted",
                    backfill_status="succeeded",
                    promoted_at=now - timedelta(days=40),
                ),
                WatchedWallet(
                    address=HEALTHY_WALLET,
                    enabled=False,
                    archived_at=(
                        now - timedelta(days=archived_days_ago) if archived_days_ago else None
                    ),
                ),
            ]
        )
        await session.commit()

        await update_wallet(session, HEALTHY_WALLET, WalletUpdate(enabled=True))
        [row] = await load_discovery_sources(session)

    assert (row.promoted, row.durable, row.undecided) == expected


class PagedFillClient:
    """Answers like Hyperliquid, with a burst of same-millisecond fills on a page boundary."""

    def __init__(self, start_ms: int) -> None:
        self.burst_ms = start_ms + 1_000_000
        fills = [hyperliquid_fill(tid, start_ms + tid) for tid in range(1, 1998)]
        fills += [hyperliquid_fill(tid, self.burst_ms) for tid in range(1998, 2006)]
        fills.append(hyperliquid_fill(2006, self.burst_ms + 5))
        self.fills = fills
        self.requests: list[tuple[str, int | None]] = []

    async def user_fills_by_time(
        self,
        *,
        start_time_ms: int,
        end_time_ms: int | None = None,
        **_: object,
    ) -> list:
        self.requests.append(("userFillsByTime", start_time_ms))
        end = end_time_ms if end_time_ms is not None else 2**63
        return [fill for fill in self.fills if start_time_ms <= fill["time"] <= end][:2000]

    async def user_fills(self, **_: object) -> list:
        self.requests.append(("userFills", None))
        return list(reversed(self.fills[-2000:]))


@pytest.mark.parametrize("newest_page", [True, False])
@pytest.mark.asyncio
async def test_fills_sharing_the_last_timestamp_of_a_page_are_not_lost(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    newest_page: bool,
) -> None:
    start_ms = int((datetime.now(UTC) - timedelta(days=30)).timestamp() * 1000)
    end_ms = None if newest_page else int(datetime.now(UTC).timestamp() * 1000)
    client = PagedFillClient(start_ms)
    async with integration_sessionmaker() as session:
        result = await import_address_fills(
            session,
            address=HEALTHY_WALLET,
            payload=WalletFillImportRequest(
                start_time_ms=start_ms,
                end_time_ms=end_ms,
                max_pages=3,
                target_fills=10000,
            ),
            client=client,  # type: ignore[arg-type]
        )
        await session.commit()
        stored = await session.scalar(select(func.count()).select_from(WalletFill))

    # The first page ends inside the burst; the rest of it is read on the next request.
    assert client.requests[0] == ("userFillsByTime", start_ms)
    assert stored == 2006
    assert result.inserted == 2006
    assert result.history_complete is True


@pytest.mark.asyncio
async def test_a_discovery_run_finishes_candidates_an_interrupted_run_left_behind(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_new_candidates(*_args: object, **_kwargs: object) -> DiscoverySourceResult:
        return DiscoverySourceResult(
            fetched=0,
            skipped=0,
            skip_reasons={},
            candidates=[],
            metadata={},
        )

    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FakeHyperliquidClient)
    monkeypatch.setattr(discovery_service, "fetch_discovery_source", no_new_candidates)
    interrupted_run = uuid4()
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                # Prefiltered but never backfilled before the worker stopped.
                DiscoveryWalletCandidate(
                    wallet_address=HEALTHY_WALLET,
                    source="hyperliquid_leaderboard_week",
                    status="accepted",
                    backfill_status="not_started",
                    last_import_run_id=interrupted_run,
                ),
                # Imported but never prefiltered before the worker stopped.
                DiscoveryWalletCandidate(
                    wallet_address=DRAWDOWN_WALLET,
                    source="hyperliquid_leaderboard_week",
                    status="discovered",
                    source_account_value_usd=Decimal("50000"),
                    source_pnl_usd=Decimal("5000"),
                    source_roi_pct=Decimal("0.1"),
                    last_import_run_id=interrupted_run,
                ),
            ]
        )
        await session.commit()

        await run_discovery_import(
            session,
            sources=["hyperliquid_leaderboard_week"],
            settings=settings(),
        )
        candidates = {
            candidate.wallet_address: candidate
            for candidate in (await session.scalars(select(DiscoveryWalletCandidate))).all()
        }

    assert candidates[HEALTHY_WALLET].backfill_status == "succeeded"
    assert candidates[DRAWDOWN_WALLET].backfill_status == "succeeded"
    assert candidates[DRAWDOWN_WALLET].fail_reason == "max_drawdown_too_high"


@pytest.mark.asyncio
async def test_a_failing_source_does_not_stop_the_import(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(source: str, **_: object) -> DiscoverySourceResult:
        if source == "hyperdash_tagged":
            raise DiscoverySourceUnavailableError("Too many requests.")
        return DiscoverySourceResult(
            fetched=3,
            skipped=3,
            skip_reasons={"missing_or_invalid_address": 3},
            candidates=[],
            metadata={},
        )

    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FakeHyperliquidClient)
    monkeypatch.setattr(discovery_service, "fetch_discovery_source", fetch)
    # The failure sits between two sources: the rollback must not touch the first
    # run, and the last source must still be imported.
    sources = ["hyperliquid_leaderboard_week", "hyperdash_tagged", "hyperliquid_leaderboard_day"]
    async with integration_sessionmaker() as session:
        session.add(
            DiscoveryWalletCandidate(
                wallet_address=HEALTHY_WALLET,
                source="hyperliquid_leaderboard_week",
                status="accepted",
                backfill_status="not_started",
            )
        )
        await session.commit()

        response = await run_discovery_import(session, sources=sources, settings=settings())

    async with integration_sessionmaker() as session:
        stored = {run.source: run for run in await session.scalars(select(DiscoveryImportRun))}

    assert [(run.source, run.status) for run in response.runs] == [
        ("hyperliquid_leaderboard_week", "succeeded"),
        ("hyperdash_tagged", "failed"),
        ("hyperliquid_leaderboard_day", "succeeded"),
    ]
    assert response.fetched == 6
    assert response.failed_sources == 1
    # The pipeline after the sources still ran.
    assert response.backfill is not None and response.backfill.backfilled == 1
    assert {source: run.status for source, run in stored.items()} == {
        run.source: run.status for run in response.runs
    }
    assert stored["hyperdash_tagged"].error == "Too many requests."


class FailingFillsClient(FakeHyperliquidClient):
    async def user_fills_by_time(self, **_: object) -> list:
        raise RuntimeError("Fills unavailable.")


@pytest.mark.asyncio
async def test_a_failing_candidate_does_not_stop_the_backfill(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_new_candidates(*_args: object, **_kwargs: object) -> DiscoverySourceResult:
        return DiscoverySourceResult(
            fetched=0,
            skipped=0,
            skip_reasons={},
            candidates=[],
            metadata={},
        )

    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FailingFillsClient)
    monkeypatch.setattr(discovery_service, "fetch_discovery_source", no_new_candidates)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                DiscoveryWalletCandidate(
                    wallet_address=address,
                    source="hyperliquid_leaderboard_week",
                    source_rank=rank,
                    status="accepted",
                    backfill_status="not_started",
                    last_seen_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
                # Only the healthy wallet passes the equity curve and fetches fills. It
                # comes first, so the others follow its rollback.
                for rank, address in enumerate(
                    (HEALTHY_WALLET, LOSING_WALLET, DRAWDOWN_WALLET), start=1
                )
            ]
        )
        await session.commit()

        response = await run_discovery_import(
            session,
            sources=["hyperliquid_leaderboard_week"],
            settings=settings(),
        )

    async with integration_sessionmaker() as session:
        candidates = {
            candidate.wallet_address: candidate
            for candidate in await session.scalars(select(DiscoveryWalletCandidate))
        }

    assert response.backfill is not None
    assert (response.backfill.failed, response.backfill.backfilled) == (1, 2)
    assert candidates[HEALTHY_WALLET].backfill_status == "failed"
    assert candidates[HEALTHY_WALLET].backfill_error == "Fills unavailable."
    assert candidates[LOSING_WALLET].backfill_status == "succeeded"
    assert candidates[DRAWDOWN_WALLET].backfill_status == "succeeded"


def round_trip_fills(
    tid: int,
    open_ms: int,
    *,
    close_ms: int | None = None,
    size: str = "5",
    exit_price: str = "102",
) -> list[dict[str, Any]]:
    """One long entered at 100. At size 5 the healthy wallet's copy is about 24 USD."""

    pnl = (Decimal(exit_price) - Decimal("100")) * Decimal(size)
    return [
        hyperliquid_fill(tid, open_ms) | {"sz": size},
        hyperliquid_fill(tid + 1, close_ms or open_ms + 1_800_000)
        | {"px": exit_price, "sz": size, "side": "A", "dir": "Close Long"}
        | {"startPosition": size, "closedPnl": str(pnl)},
    ]


def closed_trade_fills(start_ms: int, count: int, **trade: str) -> list[dict[str, Any]]:
    """Profitable long round trips, one per hour, that pass the trade quality checks."""

    return [
        fill
        for index in range(count)
        for fill in round_trip_fills(2 * index + 1, start_ms + index * 3_600_000, **trade)
    ]


class FillServingHyperliquidClient(FakeHyperliquidClient):
    fills: list[dict[str, Any]] = []

    async def user_fills_by_time(self, *, user: str, start_time_ms: int, **_: object) -> list:
        self.fill_requests.append((user, start_time_ms))
        return [fill for fill in self.fills if fill["time"] >= start_time_ms]


@pytest.mark.asyncio
async def test_a_promoted_candidate_continues_pool_import_from_its_backfill(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_ms = int((datetime.now(UTC) - timedelta(days=10)).timestamp() * 1000)
    FillServingHyperliquidClient.fills = closed_trade_fills(start_ms, 25)
    FakeHyperliquidClient.instances = []
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FillServingHyperliquidClient)
    backfill_settings = settings().model_copy(
        update={"discovery_candidate_backfill_days": 90, "pool_fill_import_days": 90}
    )
    async with integration_sessionmaker() as session:
        session.add(
            DiscoveryWalletCandidate(
                wallet_address=HEALTHY_WALLET,
                source="test",
                status="accepted",
                backfill_status="not_started",
            )
        )
        await session.commit()

        result = await backfill_discovery_candidates(
            session,
            source=None,
            limit=10,
            retry_failed=False,
            settings=backfill_settings,
        )
        candidate = await session.scalar(select(DiscoveryWalletCandidate))
        wallet = await session.scalar(
            select(WatchedWallet).where(WatchedWallet.address == HEALTHY_WALLET)
        )
        due = await load_due_pool_fill_targets(
            session,
            limit=10,
            min_wallet_interval_seconds=1800,
        )

    latest_fill_ms = max(fill["time"] for fill in FillServingHyperliquidClient.fills)
    assert result.pool_inserted == 1
    assert candidate is not None and wallet is not None
    assert candidate.status == "promoted"
    assert candidate.promoted_at is not None
    assert candidate.last_backfilled_at is not None
    assert candidate.promoted_at >= candidate.last_backfilled_at
    # The backfill counts as the first pool poll, so the wallet is not due again yet.
    assert wallet.last_polled_at == candidate.last_backfilled_at
    assert wallet.last_seen_fill_at == datetime.fromtimestamp(latest_fill_ms / 1000, tz=UTC)
    assert due == []


def days_ago_ms(days: float) -> int:
    return int((datetime.now(UTC) - timedelta(days=days)).timestamp() * 1000)


@pytest.mark.parametrize(
    ("fills", "fail_reason"),
    [
        # 25 trades in the 90 days fetched, but only 10 of them in the 60 days scored.
        pytest.param(
            lambda: (
                closed_trade_fills(days_ago_ms(80), 15)
                + [
                    fill | {"tid": fill["tid"] + 1000}
                    for fill in closed_trade_fills(days_ago_ms(10), 10)
                ]
            ),
            "too_few_closed_trades",
            id="old-trades",
        ),
        # A 100 USD trade is about 5 USD at our size, below the 10 USD minimum order.
        pytest.param(
            lambda: closed_trade_fills(days_ago_ms(10), 25, size="1"),
            "copy_size_too_small",
            id="small-copies",
        ),
        # 5 bps gross per round trip does not pay for a taker fee on both sides.
        pytest.param(
            lambda: closed_trade_fills(days_ago_ms(10), 25, exit_price="100.05"),
            "copy_cost_not_covered",
            id="thin-edge",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_wallet_the_score_would_cap_is_not_admitted(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    fills: Callable[[], list[dict[str, Any]]],
    fail_reason: str,
) -> None:
    FillServingHyperliquidClient.fills = fills()
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FillServingHyperliquidClient)
    async with integration_sessionmaker() as session:
        session.add(
            DiscoveryWalletCandidate(
                wallet_address=HEALTHY_WALLET,
                source="test",
                status="accepted",
                backfill_status="not_started",
            )
        )
        await session.commit()

        result = await backfill_discovery_candidates(
            session,
            source=None,
            limit=10,
            retry_failed=False,
            settings=settings().model_copy(update={"discovery_candidate_backfill_days": 90}),
        )
        stored_fills = await session.scalar(select(func.count()).select_from(WalletFill))
        pool_wallets = await session.scalar(select(func.count()).select_from(WatchedWallet))

    assert result.reject_reasons == {fail_reason: 1}
    assert (stored_fills, pool_wallets) == (0, 0)


@pytest.mark.asyncio
async def test_admission_measures_a_candidate_exactly_as_the_score_does(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Trades of mixed size: closed before the window, opened before it and closed
    # inside, closed inside, and one still open with part of it closed.
    fills = [
        *round_trip_fills(1, days_ago_ms(85)),
        *round_trip_fills(3, days_ago_ms(65), close_ms=days_ago_ms(50), size="7"),
        *closed_trade_fills(days_ago_ms(20), 14),
        *closed_trade_fills(days_ago_ms(10), 9, size="1"),
        *round_trip_fills(5, days_ago_ms(1), size="4"),
    ]
    fills[-1] |= {"sz": "2", "closedPnl": "4"}
    FillServingHyperliquidClient.fills = [
        fill | {"tid": index, "hash": f"0x{index:064x}"} for index, fill in enumerate(fills)
    ]
    monkeypatch.setattr(discovery_service, "HyperliquidClient", FillServingHyperliquidClient)
    config = settings().model_copy(
        update={"discovery_candidate_backfill_days": 90, "scoring_current_drawdown_enabled": False}
    )
    async with integration_sessionmaker() as session:
        session.add(
            DiscoveryWalletCandidate(
                wallet_address=HEALTHY_WALLET,
                source="test",
                status="accepted",
                backfill_status="not_started",
            )
        )
        await session.commit()
        result = await backfill_discovery_candidates(
            session, source=None, limit=10, retry_failed=False, settings=config
        )
        admission = await load_candidate_trade_metrics(
            session,
            address=HEALTHY_WALLET,
            equity=equity_metrics_from_portfolio(
                PORTFOLIOS[HEALTHY_WALLET],
                min_points=config.scoring_equity_min_points,
                min_coverage_days=config.scoring_equity_min_coverage_days,
                min_account_value_usd=config.scoring_equity_min_account_value_usd,
            ),
            settings=config,
        )
        [score] = await load_wallet_score_metrics(
            session,
            settings=config,
            now=datetime.now(UTC),
            include_disabled=False,
        )

    assert result.pool_inserted == 1
    assert (admission.closed_trade_count, admission.open_trade_count) == (24, 1)
    assert admission.copy_size_ratio == Decimal("0.6250")
    assert admission.cost_coverage_ratio is not None
    assert (
        admission.fill_count,
        admission.closed_trade_count,
        admission.open_trade_count,
        admission.ignored_fill_count,
        admission.net_pnl_usd,
        admission.average_trade_notional_usd,
        admission.max_drawdown_pct,
        admission.copy_size_ratio,
        admission.cost_coverage_ratio,
    ) == (
        score.fill_count,
        score.trade_count,
        score.open_trade_count,
        score.ignored_fill_count,
        score.net_pnl_usd,
        score.average_trade_notional_usd,
        score.equity_max_drawdown_pct,
        copy_size_metrics(score, settings=config).ratio,
        cost_coverage_ratio(score),
    )
