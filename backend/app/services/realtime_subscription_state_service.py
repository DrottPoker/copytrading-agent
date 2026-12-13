import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Setting

REALTIME_SUBSCRIPTION_STATE_KEY = "realtime_subscription_state"
# Sources the exit watcher polls because they hold copies but no realtime slot.
EXIT_WATCH_STATE_KEY = "copy_exit_watch_state"
# The exit watch state counts as stale after this many of its poll intervals.
EXIT_WATCH_STALE_POLL_INTERVALS = 3
ACTIVE_SUBSCRIPTION_STATUSES = frozenset({"connecting", "connected"})
SUBSCRIPTION_STATUSES = ACTIVE_SUBSCRIPTION_STATUSES | frozenset({"idle", "disconnected"})


def realtime_subscription_stale_after_seconds(refresh_seconds: int) -> int:
    return max(refresh_seconds * 3, 30)


@dataclass(frozen=True)
class RealtimeSubscriptionSnapshot:
    status: str
    desired_wallets: tuple[str, ...]
    monitored_wallets: frozenset[str]
    worker_role: str | None
    worker_instance_id: str | None
    updated_at: datetime | None
    exit_watched_wallets: frozenset[str] = frozenset()
    reconnect_reason: str | None = None
    disconnected_at: datetime | None = None
    recovery_seconds: float | None = None


async def mark_realtime_subscription_state(
    session: AsyncSession,
    *,
    status: str,
    desired_wallets: list[str] | tuple[str, ...],
    monitored_wallets: list[str] | tuple[str, ...],
    worker_role: str,
    worker_instance_id: str,
    reconnect_reason: str | None = None,
    disconnected_at: datetime | None = None,
    recovery_seconds: float | None = None,
    observed_at: datetime | None = None,
) -> None:
    normalized_status = status if status in SUBSCRIPTION_STATUSES else "disconnected"
    desired = normalize_wallets(desired_wallets)
    monitored = [wallet for wallet in normalize_wallets(monitored_wallets) if wallet in desired]
    if normalized_status not in ACTIVE_SUBSCRIPTION_STATUSES:
        monitored = []
    now = observed_at or datetime.now(UTC)
    value = {
        "status": normalized_status,
        "desiredWallets": desired,
        "monitoredWallets": monitored,
        "workerRole": worker_role,
        "reconnectReason": reconnect_reason,
        "disconnectedAt": disconnected_at.isoformat() if disconnected_at else None,
        "recoverySeconds": recovery_seconds,
        "workerInstanceId": worker_instance_id,
        "updatedAt": now.isoformat(),
    }
    stmt = insert(Setting).values(key=REALTIME_SUBSCRIPTION_STATE_KEY, value=value)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"value": stmt.excluded.value},
        )
    )


async def mark_exit_watch_state(
    session: AsyncSession,
    *,
    watched_wallets: list[str] | tuple[str, ...],
    worker_instance_id: str,
    poll_interval_seconds: float,
    observed_at: datetime | None = None,
) -> None:
    """Store the watched sources and how often the watcher polls them right now."""

    now = observed_at or datetime.now(UTC)
    value = {
        "watchedWallets": normalize_wallets(watched_wallets),
        "workerInstanceId": worker_instance_id,
        "pollIntervalSeconds": poll_interval_seconds,
        "updatedAt": now.isoformat(),
    }
    stmt = insert(Setting).values(key=EXIT_WATCH_STATE_KEY, value=value)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"value": stmt.excluded.value},
        )
    )


async def load_realtime_subscription_state(
    session: AsyncSession,
    *,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> RealtimeSubscriptionSnapshot:
    stored = {
        setting.key: setting
        for setting in (
            await session.scalars(
                select(Setting).where(
                    Setting.key.in_((REALTIME_SUBSCRIPTION_STATE_KEY, EXIT_WATCH_STATE_KEY))
                )
            )
        ).all()
    }
    snapshot = parse_realtime_subscription_state(
        setting_value(stored.get(REALTIME_SUBSCRIPTION_STATE_KEY)),
        stale_after_seconds=stale_after_seconds,
        now=now,
    )
    return replace(
        snapshot,
        exit_watched_wallets=parse_exit_watched_wallets(
            setting_value(stored.get(EXIT_WATCH_STATE_KEY)),
            stale_after_seconds=stale_after_seconds,
            now=now,
        ),
    )


def setting_value(setting: Setting | None) -> dict[str, Any]:
    value = dict(setting.value) if setting is not None and isinstance(setting.value, dict) else {}
    if setting is not None and "updatedAt" not in value and setting.updated_at is not None:
        value["updatedAt"] = setting.updated_at.isoformat()
    return value


def parse_exit_watched_wallets(
    value: dict[str, Any],
    *,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> frozenset[str]:
    """The sources the exit watcher polls, or none when its state went stale.

    The watcher slows down when it follows many sources, so its state is stale
    only after several of its own poll intervals passed without an update.
    """

    observed_at = now or datetime.now(UTC)
    updated_at = parse_datetime(value.get("updatedAt"))
    stale_after = max(
        float(stale_after_seconds),
        EXIT_WATCH_STALE_POLL_INTERVALS * exit_watch_poll_interval_seconds(value),
    )
    if updated_at is None or max((observed_at - updated_at).total_seconds(), 0) > stale_after:
        return frozenset()
    return frozenset(normalize_wallets(value.get("watchedWallets")))


def exit_watch_poll_interval_seconds(value: dict[str, Any]) -> float:
    interval = value.get("pollIntervalSeconds")
    if isinstance(interval, bool) or not isinstance(interval, int | float):
        return 0.0
    return float(interval) if math.isfinite(interval) and interval > 0 else 0.0


def parse_realtime_subscription_state(
    value: dict[str, Any],
    *,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> RealtimeSubscriptionSnapshot:
    observed_at = now or datetime.now(UTC)
    updated_at = parse_datetime(value.get("updatedAt"))
    is_stale = (
        updated_at is None
        or max((observed_at - updated_at).total_seconds(), 0) > stale_after_seconds
    )
    status = optional_string(value.get("status")) or "disconnected"
    if status not in SUBSCRIPTION_STATUSES:
        status = "disconnected"
    desired_wallets = tuple(normalize_wallets(value.get("desiredWallets")))
    monitored_wallets = frozenset(
        wallet
        for wallet in normalize_wallets(value.get("monitoredWallets"))
        if wallet in desired_wallets
    )
    if is_stale:
        status = "disconnected"
        desired_wallets = ()
        monitored_wallets = frozenset()
    elif status not in ACTIVE_SUBSCRIPTION_STATUSES:
        monitored_wallets = frozenset()
    elif not desired_wallets:
        status = "idle"
        monitored_wallets = frozenset()
    elif monitored_wallets == frozenset(desired_wallets):
        status = "connected"
    else:
        status = "connecting"
    duration = value.get("recoverySeconds")
    return RealtimeSubscriptionSnapshot(
        reconnect_reason=optional_string(value.get("reconnectReason")),
        disconnected_at=parse_datetime(value.get("disconnectedAt")) if not is_stale else None,
        recovery_seconds=duration
        if isinstance(duration, int | float) and math.isfinite(duration) and duration >= 0
        else None,
        status=status,
        desired_wallets=desired_wallets,
        monitored_wallets=monitored_wallets,
        worker_role=optional_string(value.get("workerRole")),
        worker_instance_id=optional_string(value.get("workerInstanceId")),
        updated_at=updated_at,
    )


def normalize_wallets(value: object) -> list[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    wallets: list[str] = []
    for item in value:
        wallet = optional_string(item)
        if wallet is None:
            continue
        normalized = wallet.lower()
        if normalized not in wallets:
            wallets.append(normalized)
    return wallets


def optional_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def parse_datetime(value: object) -> datetime | None:
    text = optional_string(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
