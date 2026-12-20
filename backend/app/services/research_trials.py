"""One opt-in research protocol at a time. Never use live order services."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import AuditLog, PaperAttributionPoint, ResearchTrial
from app.services import paired_study
from app.services.copy_parity import current_parity_gaps
from app.services.copy_policy import COPY_ENGINE_VERSION, copy_policy_fingerprint
from app.services.decision_history import canonical, digest
from app.services.decision_study import millis, number
from app.services.paper_trading_service import change_locked_account_enabled, lock_paper_account
from app.services.ranking_study import Row
from app.services.research_evidence import evidence
from app.services.research_review import ENGINEERING, PRIMARY, RULES, TOTAL, stage
from app.services.study_observer import clock

PAIRS = {"B": paired_study.ROUNDING, "C24": paired_study.RETAINED, "C72": paired_study.RETAINED}


def unavailable(settings: Settings) -> str | None:
    if not settings.research_trials_enabled:
        return (
            "Trial registration is disabled. Paper accounts and quality reports remain available."
        )
    if (
        settings.live_trading_enabled
        or not settings.paper_trading_enabled
        or not settings.paper_copy_enabled
    ):
        return "Trials require paper copying with live trading disabled."
    if not settings.decision_history_enabled:
        return "Enable decision history before starting a trial."
    return None


def environment(settings: Settings) -> Row:
    return {
        "network": settings.hyperliquid_network,
        "engine": COPY_ENGINE_VERSION,
        "policyHash": copy_policy_fingerprint(settings),
        "rules": RULES,
    }


def audit(session: AsyncSession, trial: ResearchTrial) -> None:
    session.add(
        AuditLog(
            actor="research",
            action="research." + trial.status,
            payload={
                "trial": str(trial.id),
                "protocolHash": trial.fingerprint,
                "resultHash": digest(trial.result) if trial.result else None,
            },
        )
    )


async def start(
    session: AsyncSession, settings: Settings, identity: UUID, kind: str, loss: Decimal
) -> ResearchTrial:
    if reason := unavailable(settings):
        raise ValueError(reason)
    if (
        kind not in PRIMARY
        or not loss.is_finite()
        or not 0 < loss <= 1000
        or loss != loss.quantize(Decimal("0.01"))
    ):
        raise ValueError("Choose a study and a loss budget between 0.01 and 1000 USD")
    await session.execute(text("SELECT pg_advisory_xact_lock(783240932)"))
    existing = await session.get(ResearchTrial, identity)
    if existing:
        if existing.protocol["kind"] != kind or number(existing.protocol["lossBudgetUsd"]) != loss:
            raise ValueError("Request ID already used for a different protocol")
        return existing
    if await session.scalar(select(ResearchTrial.id).where(ResearchTrial.status == "running")):
        raise ValueError("Another trial is already running")
    count = await session.scalar(select(func.count()).select_from(ResearchTrial)) or 0
    now = clock()
    protocol: Row = {
        **environment(settings),
        "id": str(identity),
        "kind": kind,
        "primary": PRIMARY[kind],
        "trialNumber": count + 1,
        "capitalUsd": "1000",
        "lossBudgetUsd": str(loss),
        "registered": now,
    }
    progress: Row = {"index": 0, "sequence": 0, "due": now, "history": []}
    if kind in PAIRS:
        entry = await paired_study.start(
            session,
            settings,
            Decimal(1000),
            7,
            version=PAIRS[kind],
            hours=int(kind[1:]) if kind.startswith("C") else None,
        )
        assert entry.payload
        pair = entry.payload["protocol"]
        protocol.update(
            pairStart=pair["start"],
            pairId=str(entry.id),
            pairHash=entry.payload["hash"],
            accounts=pair["accounts"],
        )
        progress.update(
            end=millis(datetime.fromisoformat(pair["end"])),
            observed=millis(datetime.fromisoformat(pair["start"])),
        )
        progress["due"] = progress["end"]
    trial = ResearchTrial(
        id=identity,
        status="running",
        protocol=protocol,
        fingerprint=digest(protocol),
        progress=progress,
    )
    session.add(trial)
    audit(session, trial)
    await session.flush()
    return trial


async def finish(
    session: AsyncSession, settings: Settings, trial: ResearchTrial, status: str, result: Row
) -> None:
    if trial.status != "running":
        return
    if trial.fingerprint != digest(trial.protocol):
        raise ValueError("Protocol fingerprint mismatch")
    # Only stop entries for the two exact activations this enrollment created.
    for spec in sorted(trial.protocol.get("accounts", {}).values(), key=lambda s: s["key"]):
        account = await lock_paper_account(session, account_key=spec["key"])
        if (
            not account
            or str(account.account_id) != spec["id"]
            or account.balance_epoch != spec["epoch"]
            or account.copy_started_at is None
            or account.copy_started_at != datetime.fromisoformat(trial.protocol["pairStart"])
        ):
            result.setdefault("reasons", []).append("changed_account_check_manually")
            continue
        if account.enabled:
            await change_locked_account_enabled(session, account, enabled=False, settings=settings)
    trial.status = status
    trial.result = json.loads(canonical(result))
    audit(session, trial)


def pair_summary(kind: str, report: Row) -> Row | None:
    if kind not in PAIRS or not report:
        return None
    role = "waiting" if kind == "B" else "timeout"
    candidate = report.get(role) or {}
    control = report.get("control") or {}
    tested = bool(candidate.get("waitedForMinimum" if kind == "B" else "forcedExecutions"))
    metrics = {}
    for name, account in (("control", control), ("candidate", candidate)):
        execution = account.get("execution") or {}
        metrics[name] = {
            "turnover": execution.get("turnover"),
            "fees": (account.get("reconciliation") or {}).get("fees"),
            "maxDrawdown": (account.get("curve") or {}).get("maxDrawdown"),
            "excess": account.get("executedExcessUsd"),
            "unfilled": account.get("unfilledAtCutoff"),
            "retained": account.get("retainedNotionalHoursUsd"),
        }
    return {
        "observed": tested,
        "matched": (report.get("sourceParts") or {}).get("matched"),
        **metrics,
        **{
            k: candidate.get(k)
            for k in (
                "forcedExecutions",
                "forcedCompletions",
                "overdueSamples",
                "maxExitDelaySeconds",
                "waitedForMinimum",
                "enteredAfterWaiting",
                "unfilledAfterWaiting",
            )
        },
        "forcedFeesUsd": candidate.get("forcedFeesUsd") if tested else None,
        "forcedShortfallUsd": candidate.get("forcedShortfallUsd") if tested else None,
    }


def public(trial: ResearchTrial) -> Row:
    p, state = trial.protocol, trial.progress
    pair = p["kind"] in PAIRS
    history = state["history"]
    return {
        "id": str(trial.id),
        "status": trial.status,
        "kind": p["kind"],
        "primary": p["primary"],
        "trialNumber": p["trialNumber"],
        "registered": p["registered"],
        "fingerprint": trial.fingerprint,
        "lossBudgetUsd": p["lossBudgetUsd"],
        "capitalUsd": p["capitalUsd"],
        "accounts": {k: v["key"] for k, v in p.get("accounts", {}).items()},
        "stage": "paper_pair" if pair else stage(state["index"]),
        "currentWeek": state["index"] + 1,
        "totalWeeks": 1 if pair else TOTAL,
        "completedWeeks": len(history) if not pair else int(trial.status == "complete"),
        "samples": state["sequence"],
        "observed": state.get("observed"),
        "due": state["due"],
        "end": state.get("end"),
        "closed": sum(row["closed"] for i, row in enumerate(history) if stage(i) == "validation"),
        "result": {
            **{
                k: v
                for k, v in trial.result.items()
                if k not in {"report", "bestWallet"}
                and (trial.status == "complete" or k in {"verdict", "reasons"})
            },
            "pair": pair_summary(p["kind"], trial.result.get("report", {})),
        }
        if trial.result and trial.status != "running"
        else None,
    }


async def dashboard(session: AsyncSession, settings: Settings) -> Row:
    trials = await session.scalars(
        select(ResearchTrial).order_by(ResearchTrial.created_at.desc()).limit(50)
    )
    results = []
    for trial in trials:
        item = public(trial)
        if trial.status == "running" and trial.protocol["kind"] in PAIRS:
            point = PaperAttributionPoint
            accounts = [
                (spec["key"], spec["epoch"]) for spec in trial.protocol["accounts"].values()
            ]
            first = datetime.fromisoformat(trial.protocol["pairStart"])
            at = await session.scalar(
                select(point.observed_at)
                .where(
                    tuple_(point.account_key, point.balance_epoch).in_(accounts),
                    point.observed_at.between(
                        first, datetime.fromtimestamp(trial.progress["end"] / 1000, UTC)
                    ),
                    (point.observed_at == first) | point.boundary.is_(False),
                    point.state["equity"].astext.is_not(None),
                )
                .group_by(point.observed_at)
                .having(func.count(func.distinct(point.account_key)) == 2)
                .order_by(point.observed_at.desc())
                .limit(1)
            )
            item["observed"] = millis(at) if at else None
        results.append(item)
    return {
        "blocked": unavailable(settings),
        "evidence": await evidence(session, settings),
        "trials": results,
        "engineering": ENGINEERING,
        "parityGaps": [gap.key for gap in current_parity_gaps()],
        "liveEligible": False,
        "now": clock(),
    }
