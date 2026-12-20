import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, delete, or_, select, tuple_, update
from sqlalchemy.orm import aliased

from app.db.models import RealtimeExecutionInbox
from app.services.realtime_fill_service import StoredRealtimeFills

logger = logging.getLogger(__name__)
EXIT_ADVANCE = timedelta(seconds=1)


@dataclass(frozen=True, slots=True)
class ClaimedRealtimeExecution:
    inbox_id: UUID
    stored: StoredRealtimeFills
    attempt_count: int


async def claim_next_realtime_execution(
    sessionmaker: Any,
    *,
    owner: str,
    claim_timeout_seconds: int,
    retry_base_seconds: int,
    allow_snapshots: bool = True,
    busy_wallets: tuple[str, ...] = (),
) -> ClaimedRealtimeExecution | None:
    now = datetime.now(UTC)
    stale_before = now - timedelta(seconds=claim_timeout_seconds)
    item = RealtimeExecutionInbox
    other = aliased(RealtimeExecutionInbox)
    # A locked head or a snapshot waiting for capacity still precedes later
    # work for its source. A retry in backoff yields to ready work as before.
    blocked = (
        select(other.id)
        .where(
            other.wallet_address == item.wallet_address,
            other.id != item.id,
            or_(
                and_(other.status == "processing", other.claimed_at > stale_before),
                and_(
                    or_(other.status == "processing", other.available_at <= now),
                    tuple_(other.available_at, other.created_at, other.id)
                    < tuple_(item.available_at, item.created_at, item.id),
                ),
            ),
        )
        .exists()
    )
    query = select(item).where(~blocked)
    if not allow_snapshots:
        query = query.where(item.payload["isSnapshot"].as_string().is_distinct_from("true"))
    if busy_wallets:
        query = query.where(item.wallet_address.not_in(busy_wallets))
    # Rank only eligible source heads. A retry never runs before available_at.
    priority = case(
        (item.payload["hasExit"].as_string() == "true", item.available_at - EXIT_ADVANCE),
        else_=item.available_at,
    )
    async with sessionmaker() as session:
        inbox = await session.scalar(
            query.where(
                or_(
                    and_(
                        RealtimeExecutionInbox.status == "pending",
                        RealtimeExecutionInbox.available_at <= now,
                    ),
                    and_(
                        RealtimeExecutionInbox.status == "processing",
                        or_(
                            RealtimeExecutionInbox.claimed_at.is_(None),
                            RealtimeExecutionInbox.claimed_at <= stale_before,
                        ),
                    ),
                )
            )
            .order_by(
                priority,
                RealtimeExecutionInbox.available_at.asc(),
                RealtimeExecutionInbox.created_at.asc(),
                RealtimeExecutionInbox.id.asc(),
            )
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if inbox is None:
            return None

        inbox.attempt_count += 1
        try:
            stored = StoredRealtimeFills.from_execution_payload(
                inbox.payload,
                inbox_id=str(inbox.id),
                fallback_observed_at=inbox.created_at,
            )
            if stored.wallet_address != inbox.wallet_address:
                raise ValueError("Realtime execution wallet does not match the inbox source.")
        except ValueError as exc:
            inbox.status = "pending"
            inbox.available_at = now + timedelta(
                seconds=realtime_execution_retry_delay_seconds(
                    inbox.attempt_count,
                    base_seconds=retry_base_seconds,
                )
            )
            inbox.claimed_at = None
            inbox.claimed_by = None
            inbox.last_error = limited_error(exc)
            await session.commit()
            logger.error("Invalid realtime execution inbox payload id=%s: %s", inbox.id, exc)
            return None

        claimed_at = datetime.now(UTC)
        inbox.status = "processing"
        inbox.claimed_at = claimed_at
        inbox.claimed_by = owner
        inbox.last_error = None
        await session.commit()
        # Attempt clocks belong to the claim, never to the durable input.
        stored.execution_rows = [
            dict(row, _claimed_at=claimed_at.isoformat(), _attempt=inbox.attempt_count)
            for row in stored.rows_for_execution
        ]
        return ClaimedRealtimeExecution(
            inbox_id=inbox.id,
            stored=stored,
            attempt_count=inbox.attempt_count,
        )


async def renew_realtime_execution(sessionmaker: Any, *, inbox_id: UUID, owner: str) -> bool:
    async with sessionmaker() as session:
        result = await session.execute(
            update(RealtimeExecutionInbox)
            .where(
                RealtimeExecutionInbox.id == inbox_id,
                RealtimeExecutionInbox.status == "processing",
                RealtimeExecutionInbox.claimed_by == owner,
            )
            .values(claimed_at=datetime.now(UTC))
        )
        await session.commit()
        return bool(result.rowcount)


async def complete_realtime_execution(
    sessionmaker: Any,
    *,
    inbox_id: UUID,
    owner: str,
) -> bool:
    async with sessionmaker() as session:
        result = await session.execute(
            delete(RealtimeExecutionInbox).where(
                RealtimeExecutionInbox.id == inbox_id,
                RealtimeExecutionInbox.status == "processing",
                RealtimeExecutionInbox.claimed_by == owner,
            )
        )
        await session.commit()
        return bool(result.rowcount)


async def retry_realtime_execution(
    sessionmaker: Any,
    *,
    inbox_id: UUID,
    owner: str,
    attempt_count: int,
    error: BaseException | str,
    retry_base_seconds: int,
    immediate: bool = False,
) -> bool:
    delay_seconds = (
        0
        if immediate
        else realtime_execution_retry_delay_seconds(
            attempt_count,
            base_seconds=retry_base_seconds,
        )
    )
    async with sessionmaker() as session:
        result = await session.execute(
            update(RealtimeExecutionInbox)
            .where(
                RealtimeExecutionInbox.id == inbox_id,
                RealtimeExecutionInbox.status == "processing",
                RealtimeExecutionInbox.claimed_by == owner,
            )
            .values(
                status="pending",
                available_at=datetime.now(UTC) + timedelta(seconds=delay_seconds),
                claimed_at=None,
                claimed_by=None,
                last_error=limited_error(error),
            )
        )
        await session.commit()
        return bool(result.rowcount)


def realtime_execution_retry_delay_seconds(
    attempt_count: int,
    *,
    base_seconds: int,
) -> int:
    exponent = min(max(attempt_count - 1, 0), 6)
    return min(max(base_seconds, 1) * (2**exponent), 300)


def limited_error(error: BaseException | str) -> str:
    value = str(error) or error.__class__.__name__
    return value[:2000]
