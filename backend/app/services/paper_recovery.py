"""Bounded, crash-safe discovery of source fills and independent exit retries."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Numeric, case, cast, func, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    PaperBookDepth,
    PaperCopyAllocation,
    PaperCopyFill,
    PaperFillChange,
    PaperFundingExposure,
    PaperFundingHour,
    PaperPosition,
    PaperRecoveryCursor,
    PaperTradingAccount,
    WalletFill,
    WatchedWallet,
)
from app.schemas.paper_trading import PaperRecoveryHealth
from app.services.copy_signal_service import source_fill_from_wallet_fill
from app.services.source_fill_ordering import SOURCE_CLOSE_DIRECTIONS, source_fill_order_key

OVERLAP_MS = 5 * 60 * 1000


@dataclass(frozen=True)
class ReplayPage:
    source: str
    generation: int
    fills: list[dict[str, Any]]


async def recovery_sources(session: AsyncSession, *, max_sources: int) -> list[str]:
    held = select(PaperPosition.source_wallet).distinct().subquery()
    candidates = (
        select(held.c.source_wallet)
        .union(
            select(PaperCopyAllocation.source_wallet).where(PaperCopyAllocation.active.is_(True)),
            select(PaperRecoveryCursor.source_wallet).where(
                or_(
                    PaperRecoveryCursor.pending.is_not(None),
                    PaperRecoveryCursor.high_water.is_not(None),
                )
            ),
        )
        .subquery()
    )
    source = candidates.c.source_wallet
    # Oldest turn first. Open exposure wins ties, including the first pass.
    return list(
        await session.scalars(
            select(source)
            .outerjoin(PaperRecoveryCursor, PaperRecoveryCursor.source_wallet == source)
            .outerjoin(held, held.c.source_wallet == source)
            .where(source != "")
            .order_by(
                PaperRecoveryCursor.last_attempt_at.asc().nulls_first(),
                held.c.source_wallet.is_(None),
                source,
            )
            .limit(max_sources)
        )
    )


async def begin_turn(session: AsyncSession, source: str) -> None:
    stmt = insert(PaperRecoveryCursor).values(
        source_wallet=source, last_attempt_at=func.clock_timestamp()
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["source_wallet"], set_={"last_attempt_at": func.clock_timestamp()}
        )
    )
    await session.commit()


async def bootstrap_start(session: AsyncSession, source: str) -> int:
    opened = await session.scalar(
        select(func.min(PaperPosition.opened_at)).where(PaperPosition.source_wallet == source)
    )
    started = await session.scalar(
        select(func.min(PaperTradingAccount.copy_started_at)).where(
            PaperTradingAccount.enabled.is_(True), PaperTradingAccount.archived_at.is_(None)
        )
    )
    selected = await session.scalar(
        select(WatchedWallet.copy_eligibility_started_at).where(WatchedWallet.address == source)
    )
    anchor = max(t for t in (started, selected) if t is not None) if started or selected else None
    if opened is not None:
        anchor = min(opened, anchor) if anchor else opened
    return max(0, int(anchor.timestamp() * 1000) - OVERLAP_MS) if anchor else 0


async def read_window(
    session: AsyncSession, cursor: PaperRecoveryCursor, limit: int
) -> list[WalletFill]:
    """Mirror source_fill_order_key in SQL, including ties across page boundaries."""
    source = cursor.source_wallet
    close = WalletFill.raw_json["dir"].astext.in_(sorted(SOURCE_CLOSE_DIRECTIONS))
    start = WalletFill.raw_json["startPosition"].astext
    magnitude = case(
        (
            start.op("~")(r"^[+-]?([0-9]+[.]?[0-9]*|[.][0-9]+)([eE][+-]?[0-9]+)?$"),
            func.abs(cast(start, Numeric)),
        ),
        else_=0,
    )
    external = WalletFill.external_fill_id
    numeric = external.op("~")("^[0-9]+$")
    order = (
        WalletFill.timestamp_ms,
        WalletFill.coin.collate("C"),
        case((close, 0), else_=1),
        case((close, -magnitude), else_=magnitude),
        case((numeric, 0), else_=1),
        case((numeric, cast(external, Numeric)), else_=0),
        external.collate("C"),
    )
    assert cursor.high_water is not None
    stmt = select(WalletFill).where(WalletFill.wallet_address == source)
    if cursor.completed < 0:
        stmt = stmt.outerjoin(PaperFillChange, PaperFillChange.fill_id == WalletFill.id).where(
            WalletFill.timestamp_ms >= cursor.window_start_ms,
            or_(PaperFillChange.revision.is_(None), PaperFillChange.revision <= cursor.high_water),
        )
    else:
        stmt = stmt.join(PaperFillChange, PaperFillChange.fill_id == WalletFill.id).where(
            PaperFillChange.source_wallet == source,
            PaperFillChange.revision > cursor.completed,
            PaperFillChange.revision <= cursor.high_water,
        )
    if cursor.after_key:
        ms, coin, direction, size, kind, number, external_id = cursor.after_key
        stmt = stmt.where(
            tuple_(*order)
            > tuple_(
                int(ms),
                coin,
                int(direction),
                Decimal(size),
                int(kind),
                Decimal(number),
                external_id,
            )
        )
    return list(
        await session.scalars(
            stmt.order_by(*order).limit(limit + 1).execution_options(populate_existing=True)
        )
    )


async def stage_page(session: AsyncSession, source: str, limit: int) -> ReplayPage | None:
    """Advance the keyset and persist its full inputs atomically before doing any I/O."""
    if limit < 1:
        raise ValueError("Recovery page size must be positive.")
    cursor = await session.get(
        PaperRecoveryCursor, source, with_for_update=True, populate_existing=True
    )
    if cursor is None:
        raise ValueError("Recovery turn has not started.")
    if cursor.pending:
        page = ReplayPage(source, cursor.generation, cursor.pending)
        await session.commit()
        return page
    if cursor.high_water is None:
        if cursor.completed < 0:
            cursor.window_start_ms = await bootstrap_start(session, source)
        # A sequence alone can miss an earlier insert whose transaction commits late.
        # Wait for existing writers, then take a fresh READ COMMITTED snapshot.
        # Let the next source run if an ingestion transaction is stuck.
        await session.execute(text("SET LOCAL lock_timeout = '5s'"))
        await session.execute(
            text("select pg_advisory_xact_lock(hashtext('paper_ingest'),hashtext(:source))"),
            {"source": source},
        )
        newest = await session.scalar(
            select(func.max(PaperFillChange.revision)).where(
                PaperFillChange.source_wallet == source
            )
        )
        if cursor.completed >= 0 and (newest or 0) <= cursor.completed:
            cursor.stalled_passes = 0
            await session.commit()
            return None
        cursor.high_water = max(cursor.completed, newest or 0)
        # Release the ingestion fence before reading or sorting the page.
        await session.commit()
        return await stage_page(session, source, limit)
    rows = await read_window(session, cursor, limit)
    fills = [
        dict(
            source_fill_from_wallet_fill(row),
            observedAt=row.received_at.isoformat(),
            windowEnd=cursor.high_water,
        )
        for row in rows[:limit]
    ]
    if len(rows) > limit:
        cursor.after_key = [str(x) for x in source_fill_order_key(fills[-1])]
    else:
        cursor.completed = cursor.high_water
        cursor.high_water = None
        cursor.after_key = None
        cursor.stalled_passes = 0
    staged = None
    if fills:
        cursor.generation += 1
        cursor.discovered += len(fills)
        cursor.pending = fills
        cursor.pending_since = datetime.now(UTC)
        staged = ReplayPage(source, cursor.generation, fills)
    await session.commit()
    return staged


async def acknowledge_page(session: AsyncSession, page: ReplayPage, duplicates: int) -> None:
    """Complete only the staged generation, inside the decision transaction."""
    await session.execute(
        update(PaperRecoveryCursor)
        .where(
            PaperRecoveryCursor.source_wallet == page.source,
            PaperRecoveryCursor.generation == page.generation,
            PaperRecoveryCursor.pending.is_not(None),
        )
        .values(
            pending=None,
            pending_since=None,
            last_progress_at=func.clock_timestamp(),
            duplicates=PaperRecoveryCursor.duplicates + duplicates,
            stalled_passes=0,
        )
        .execution_options(synchronize_session=False)
    )


async def pending_exits(
    session: AsyncSession, source: str, limit: int
) -> tuple[list[dict[str, Any]], dict[tuple[str, str, int], UUID]]:
    rows = await session.scalars(
        select(PaperCopyFill)
        .where(PaperCopyFill.source_wallet == source, PaperCopyFill.retry_position_id.is_not(None))
        .order_by(
            func.coalesce(PaperCopyFill.retry_attempted_at, PaperCopyFill.created_at),
            PaperCopyFill.id,
        )
        .limit(limit)
        .execution_options(populate_existing=True)
    )
    fills = {}
    targets = {}
    for row in rows:
        fill = (row.raw_payload or {}).get("sourceFill")
        if fill and row.retry_position_id is not None:
            fills[row.source_fill_id] = fill
            targets[(row.account_key, row.source_fill_id, row.sequence_index)] = (
                row.retry_position_id
            )
    return list(fills.values()), targets


async def record_stall(session: AsyncSession, source: str) -> None:
    await session.execute(
        update(PaperRecoveryCursor)
        .where(PaperRecoveryCursor.source_wallet == source)
        .values(stalled_passes=PaperRecoveryCursor.stalled_passes + 1)
    )
    await session.commit()


async def superseded_inputs(session: AsyncSession, page: ReplayPage) -> set[str]:
    """Defer a corrected input to its new revision without undoing an executed decision."""
    changed = await session.scalars(
        select(WalletFill.external_fill_id)
        .join(PaperFillChange, PaperFillChange.fill_id == WalletFill.id)
        .where(
            PaperFillChange.source_wallet == page.source,
            PaperFillChange.revision > page.fills[0]["windowEnd"],
            WalletFill.external_fill_id.in_([item["externalFillId"] for item in page.fills]),
        )
    )
    return set(changed)


async def pending_exit_summary(session: AsyncSession) -> tuple[int, datetime | None]:
    exits = (
        await session.execute(
            select(
                func.count(PaperCopyFill.id),
                func.min(func.coalesce(PaperCopyFill.retry_started_at, PaperCopyFill.created_at)),
            ).where(PaperCopyFill.retry_position_id.is_not(None))
        )
    ).one()
    manual = PaperPosition.manual_close_requested_at
    manual_count, manual_since = (
        await session.execute(select(func.count(manual), func.min(manual)))
    ).one()
    return exits[0] + manual_count, min((ts for ts in (exits[1], manual_since) if ts), default=None)


async def recovery_health(session: AsyncSession) -> PaperRecoveryHealth:
    exit_count, oldest_exit = await pending_exit_summary(session)
    depth = PaperBookDepth
    running_ms = func.greatest(0, func.extract("epoch", func.now() - depth.unpriced_since) * 1000)
    depleted, unpriced, duration = (
        await session.execute(
            select(
                func.sum(depth.depleted_orders),
                func.count(depth.unpriced_since),
                func.sum(depth.unpriced_ms + running_ms),
            )
            .join(PaperTradingAccount, PaperTradingAccount.key == depth.account_key)
            .where(PaperTradingAccount.archived_at.is_(None))
        )
    ).one()
    cursor = PaperRecoveryCursor
    summary = (
        await session.execute(
            select(
                func.min(cursor.pending_since),
                func.min(cast(cursor.pending[0]["timestampMs"].astext, Numeric)),
                func.sum(cursor.discovered),
                func.sum(cursor.duplicates),
                func.max(cursor.stalled_passes),
            )
        )
    ).one()
    oldest_ms = summary[1]
    exposure = PaperFundingExposure
    hour = PaperFundingHour
    pending, oldest, missing, missing_rates, boundaries = (
        await session.execute(
            select(
                func.count(),
                func.min(exposure.boundary),
                func.count().filter(hour.oracle.is_(None)),
                func.count().filter(hour.rate.is_(None)),
                func.count(func.distinct(exposure.boundary)),
            )
            .select_from(exposure)
            .outerjoin(hour, (hour.coin == exposure.coin) & (hour.boundary == exposure.boundary))
            .where(
                exposure.status == "pending",
                exposure.boundary <= datetime.now(UTC) - timedelta(minutes=1),
            )
        )
    ).one()
    return PaperRecoveryHealth(
        pending_funding=pending,
        oldest_funding_at=oldest,
        missing_oracles=missing,
        missing_rates=missing_rates,
        pending_funding_hours=boundaries,
        depleted_orders=depleted or 0,
        unpriced_books=unpriced,
        unpriced_ms=int(duration or 0),
        pending_exits=exit_count,
        oldest_exit_at=oldest_exit,
        oldest_pending_at=summary[0],
        replay_age_seconds=(
            max(0, int(datetime.now(UTC).timestamp()) - int(oldest_ms) // 1000)
            if oldest_ms is not None
            else None
        ),
        duplicate_rate=Decimal(summary[3] or 0) / Decimal(summary[2] or 1),
        stalled_passes=summary[4] or 0,
    )
