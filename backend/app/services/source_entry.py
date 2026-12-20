"""Read the committed source events visible to one entry decision."""

from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import WalletFill
from app.services.copy_decision import SOURCE_HISTORY_UNKNOWN, SourceCheck, check_source_lifecycle
from app.services.copy_signal_service import (
    SourceFillPart,
    plan_source_fill,
    source_fill_from_wallet_fill,
)
from app.services.decision_history import digest
from app.services.paper_diagnostics import signal_id
from app.services.source_fill_ordering import decimal_or_none

MAX_EVENTS = 512


def entry_fingerprint(fill: dict[str, Any], part: SourceFillPart) -> str:
    def amount(value: Decimal | None) -> str | None:
        if value is None:
            return None
        return str(value.normalize()) if value else "0"

    return digest(
        [
            fill["externalFillId"],
            fill["coin"],
            fill.get("timestampMs"),
            part.action,
            part.sequence_index,
            part.side,
            amount(part.start_position),
            amount(part.source_size),
            amount(decimal_or_none(fill.get("price"))),
        ]
    )


async def check_committed_source(
    session: AsyncSession,
    wallet: str,
    fill: dict[str, Any],
    part: SourceFillPart,
) -> SourceCheck:
    """One indexed statement. A new read sees closes committed during pricing."""
    candidate = str(fill["externalFillId"])
    stamp = int(fill.get("timestampMs") or 0)
    rows = await session.scalars(
        select(WalletFill)
        .where(
            WalletFill.wallet_address == wallet,
            WalletFill.coin == fill["coin"],
            WalletFill.timestamp_ms >= stamp,
        )
        .order_by(WalletFill.timestamp_ms)
        .limit(MAX_EVENTS + 1)
        .execution_options(populate_existing=True)
    )
    history = [source_fill_from_wallet_fill(row) for row in rows]
    stored = next((r for r in history if r["externalFillId"] == candidate), None)
    unknown = SourceCheck(SOURCE_HISTORY_UNKNOWN, candidate)
    try:
        if len(history) > MAX_EVENTS or (stored is None and fill.get("_require_stored")):
            check = unknown
        elif stored and (
            stored["timestampMs"] != stamp
            or decimal_or_none(stored["price"]) != decimal_or_none(fill.get("price"))
            or part not in plan_source_fill(stored)
        ):
            check = unknown
        else:
            check = check_source_lifecycle(fill, part, history)
    except DecimalException, ValueError, TypeError:
        check = unknown
    fill["_source_check"] = {
        "candidate": entry_fingerprint(fill, part),
        "status": check.status,
        "checkedAt": datetime.now(UTC).isoformat(),
        "through": signal_id(wallet, check.through),
        "rows": len(history),
        "truncated": len(history) > MAX_EVENTS,
    }
    return check
