"""A paper experiment that waits for a new position to reach the order minimum."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import PaperCopyFill, PaperTradingAccount
from app.services.copy_policy import copy_policy_fingerprint
from app.services.copy_signal_service import (
    SourceAccountState,
    SourceFillPart,
    adverse_price_drift_bps,
    decimal_or_zero,
    fill_datetime,
)
from app.services.paper_experiments import account_experiment_rules


@dataclass(frozen=True)
class Opening:
    source_size: Decimal
    reference_price: Decimal
    expires: datetime
    mode: str
    token: int
    digits: int

    def payload(self) -> dict[str, Any]:
        return {
            "sourceSize": str(self.source_size),
            "referencePrice": str(self.reference_price),
            "expiresAt": self.expires.isoformat(),
            "accountMode": self.mode,
            "collateralToken": self.token,
            "sizeDecimals": self.digits,
        }

    def blocked(self, part: SourceFillPart, price: Decimal, settings: Settings) -> str | None:
        if datetime.now(UTC) >= self.expires:
            return "source_fill_too_old"
        if (
            adverse_price_drift_bps(
                source_price=self.reference_price,
                observed_price=price,
                side=part.side,
                action=part.action,
            )
            > settings.trading_copy_max_price_drift_bps
        ):
            return "price_drift_too_high"
        return None


async def advance_opening(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    source_wallet: str,
    fill: dict[str, Any],
    part: SourceFillPart,
    state: SourceAccountState | None,
    activation: datetime | None,
    settings: Settings,
) -> Opening | None:
    """Consume the last attempt under the account lock. Only a fresh skip can renew it."""
    coin = str(fill.get("coin") or "")
    old = await session.scalar(
        select(PaperCopyFill)
        .where(
            PaperCopyFill.account_key == account.key,
            PaperCopyFill.source_wallet == source_wallet,
            PaperCopyFill.coin == coin,
            PaperCopyFill.pending_entry_until.is_not(None),
        )
        .with_for_update()
    )
    now = datetime.now(UTC)
    at = fill_datetime(fill)
    expiry = min(now, at) + timedelta(seconds=settings.trading_copy_max_entry_age_seconds or 60)
    previous_expiry = None
    if old is not None:
        previous_expiry = old.pending_entry_until
        old.pending_entry_until = None
        await session.flush()
    if (
        part.action not in {"open", "flip_open"}
        or state is None
        or not state.account_mode
        or state.collateral_token is None
        or coin not in state.size_decimals
        or not fill.get("timestampMs")
        or at > now + timedelta(seconds=1)
        or part.start_position is None
    ):
        return None
    price = decimal_or_zero(fill.get("price"))
    if not price.is_finite() or price <= 0:
        return None
    digits = state.size_decimals[coin]
    if part.start_position != 0:
        if (
            old is None
            or previous_expiry is None
            or old.side != part.side
            or at < old.filled_at
            or old.balance_epoch != account.balance_epoch
            or old.activation_at != activation
            or old.policy_fingerprint
            != copy_policy_fingerprint(settings, account_experiment_rules(account))
        ):
            return None
        previous = (old.raw_payload or {}).get("pendingEntry")
        if not isinstance(previous, dict):
            return None
        signed = Decimal(previous["sourceSize"]) * (1 if part.side == "long" else -1)
        if (
            part.start_position != signed
            or previous["accountMode"] != state.account_mode
            or previous["collateralToken"] != state.collateral_token
            or previous["sizeDecimals"] != digits
        ):
            return None
        prior_price = Decimal(previous["referencePrice"])
        price = min(price, prior_price) if part.side == "long" else max(price, prior_price)
        expiry = min(expiry, previous_expiry)
    return Opening(
        abs(part.start_position) + part.source_size,
        price,
        expiry,
        state.account_mode,
        state.collateral_token,
        digits,
    )
