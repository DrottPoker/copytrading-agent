"""Paired minimum-order study using the existing paper engine and recorded evidence."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    AuditLog,
    PaperAttributionPoint,
    PaperFundingExposure,
    PaperFundingPayment,
    PaperTradingAccount,
)
from app.services.copy_policy import (
    COPY_ENGINE_VERSION,
    copy_policy_settings,
    record_copy_policy,
)
from app.services.decision_history import canonical, digest
from app.services.paper_experiments import PaperExperimentRules
from app.services.paper_opportunities import events
from app.services.paper_trading_service import (
    insert_paper_account,
    normalize_paper_account_starting_balance,
)
from app.services.trading_account_service import sync_paper_trading_account_mirrors

type Row = dict[str, Any]
ACTION = "paper.rounding_study_started"
WAIT = PaperExperimentRules(wait_for_minimum=True)


async def start(session: AsyncSession, settings: Settings, balance: Decimal, days: int) -> AuditLog:
    """Enroll two new accounts and their protocol in the caller's transaction."""
    if settings.live_trading_enabled or not settings.paper_copy_enabled:
        raise ValueError("Use a paper-only research configuration")
    if not settings.decision_history_enabled:
        raise ValueError("Enable decision history to capture execution inputs")
    if days < 1 or not balance.is_finite() or balance <= 0:
        raise ValueError("A positive balance and whole days are required")
    amount = normalize_paper_account_starting_balance(balance)
    accounts = {}
    for role, rules in (("control", None), ("waiting", WAIT)):
        account = await insert_paper_account(
            session, starting_balance=amount, settings=settings, experiment=rules
        )
        if any(c.key == account.key for c in settings.paper_copy_accounts):
            raise ValueError("Synchronize configured accounts before enrollment")
        accounts[role] = account
    now = datetime.now(UTC)
    for account in accounts.values():
        account.copy_started_at = now
        account.enabled = True
    await session.flush()
    await record_copy_policy(
        session, settings=settings, now=now, account_keys=[a.key for a in accounts.values()]
    )
    await sync_paper_trading_account_mirrors(
        session, accounts=list(accounts.values()), network=settings.hyperliquid_network
    )
    protocol = json.loads(
        canonical(
            {
                "version": "rounding-v1",
                "engine": COPY_ENGINE_VERSION,
                "network": settings.hyperliquid_network,
                "settings": copy_policy_settings(settings),
                "start": now,
                "end": now + timedelta(days=days),
                "balance": amount,
                "primary": "waiting_minus_control_net_return",
                "accounts": {
                    name: {
                        "key": a.key,
                        "id": a.account_id,
                        "epoch": a.balance_epoch,
                        "policy": a.policy_fingerprint,
                        "rules": a.experiment_rules,
                    }
                    for name, a in accounts.items()
                },
            }
        )
    )
    entry = AuditLog(
        actor="research", action=ACTION, payload={"protocol": protocol, "hash": digest(protocol)}
    )
    session.add(entry)
    await session.flush()
    return entry


async def export(session: AsyncSession, study_id: UUID) -> Row:
    entry = await session.get(AuditLog, study_id)
    if not entry or entry.action != ACTION or not entry.payload:
        raise ValueError("Unknown rounding study")
    protocol = entry.payload["protocol"]
    if digest(protocol) != entry.payload["hash"]:
        raise ValueError("Invalid enrollment digest")
    start_at = datetime.fromisoformat(protocol["start"])
    end = datetime.fromisoformat(protocol["end"])
    if datetime.now(UTC) < end:
        raise ValueError("The frozen observation window is still open")
    result: Row = {"id": str(study_id), "protocol": protocol}
    for role, spec in protocol["accounts"].items():
        key, epoch = spec["key"], spec["epoch"]
        account = await session.get(PaperTradingAccount, key)
        if not account or str(account.account_id) != spec["id"]:
            raise ValueError("Enrolled account identity changed")
        p = PaperAttributionPoint
        samples = await session.scalars(
            select(p)
            .where(
                p.account_key == key,
                p.balance_epoch == epoch,
                p.observed_at >= start_at,
                p.observed_at <= end,
            )
            .order_by(p.observed_at, p.id)
        )
        points: list[Row] = [
            {
                "at": p.observed_at.isoformat(),
                "policy": p.policy,
                "boundary": p.boundary,
                "state": {
                    k: v
                    for k, v in p.state.items()
                    if k not in {"marks", "concentration", "lossWindow"}
                },
            }
            for p in samples
        ]
        if not points:
            raise ValueError("Missing attribution history")
        cutoff = datetime.fromisoformat(points[-1]["at"])
        orders = await events(session, key, epoch, until=cutoff, books=True)
        for row in orders:
            row.pop("nextBook", None)
            book = row.pop("book", None)
            row["bookHash"] = digest(book) if book else None
        exposure = PaperFundingExposure
        payment = PaperFundingPayment
        funding = await session.execute(
            select(exposure.status, payment.amount_usd)
            .outerjoin(
                payment,
                (payment.position_id == exposure.position_id)
                & (payment.funding_time == exposure.boundary),
            )
            .where(
                exposure.account_key == key,
                exposure.epoch == epoch,
                exposure.boundary > start_at,
                exposure.boundary <= cutoff,
            )
        )
        result[role] = {
            "points": points,
            "events": orders,
            "funding": [{"status": status, "amount": amount} for status, amount in funding],
        }
    return result
