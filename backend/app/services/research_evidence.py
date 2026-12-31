"""Private, read-only checks for the research dashboard on the connected database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import ScoreRun, ScoreRunMember, SelectionFrame
from app.services.copy_policy import COPY_ENGINE_VERSION, copy_policy_fingerprint
from app.services.decision_history import digest

# Probe only the latest generation. Never fill gaps from daily score snapshots.
LINKS = text("""
WITH selection AS (
    SELECT f.state FROM selection_frames f WHERE f.id=:frame
), selected AS (
    SELECT s.key address, s.value->>'started' started,
           state->'eligible'->s.key->>'run' generation
    FROM selection CROSS JOIN LATERAL jsonb_each(state->'sources') s
    WHERE s.value->'active'='true'::jsonb
), cohort AS (
    SELECT wallet_address, score FROM score_run_members WHERE run_id=:run
)
SELECT (SELECT count(*) FROM cohort) members, count(*) selected,
       count(*) FILTER(WHERE c.score IS NOT NULL AND s.generation=CAST(:run_text AS text)) linked,
       count(*) FILTER(WHERE s.started IS NOT NULL) activated
FROM selected s LEFT JOIN cohort c ON s.address=c.wallet_address
""")

# Use one bounded sample for all paths. Only aggregate counts leave the service.
RECENT = text("""
WITH recent AS (
    SELECT data, observed_at FROM paper_execution_events ORDER BY id DESC LIMIT 500
)
SELECT count(*) FILTER(WHERE data ? 'action') decisions,
       count(*) FILTER(WHERE data#>>'{trace,firstReceivedAt}' IS NOT NULL
                         AND data#>>'{trace,decidedAt}' IS NOT NULL) clocks,
       count(*) FILTER(WHERE jsonb_typeof(data->'book')='object') books,
       pg_database_size(current_database()) database_bytes,
       (SELECT sum(pg_total_relation_size(t::regclass)) FROM unnest(ARRAY[
           'score_runs','score_run_members','selection_frames',
           'paper_attribution_points','paper_execution_events','research_records'
       ]) t) history_bytes
FROM recent WHERE observed_at>=:since
""")


def band(addresses: set[str], samples: dict[str, Any]) -> dict[str, Any]:
    covered = [samples[w] for w in sorted(addresses) if w in samples]
    profit = sum((Decimal(r["positive"]) for r in covered), Decimal(0))
    rapid = sum((Decimal(r["positiveWithin10s"]) for r in covered), Decimal(0))
    return {
        "wallets": len(addresses),
        "covered": sum(r["timed"] > 0 for r in covered),
        "closed": sum(r["closed"] for r in covered),
        "timed": sum(r["timed"] for r in covered),
        "within10s": sum(r["within10s"] for r in covered),
        "positiveShare": float(rapid / profit) if profit else None,
    }


async def selection_summary(
    session: AsyncSession, run: ScoreRun, frame: SelectionFrame
) -> dict[str, Any] | None:
    if not run.inputs.get("windowDays") or not run.completed_at < frame.effective_at:
        return None
    pool = frame.state["eligible"]
    active = {w for w, row in frame.state["sources"].items() if row["active"]}
    if not active.issubset(pool):
        return None
    member = ScoreRunMember
    rows = await session.execute(
        select(
            member.wallet_address,
            member.score,
            member.inputs["wallet"],
            member.inputs["holding"],
        ).where(member.run_id == run.id)
    )
    samples = {}
    for address, score, wallet, holding in rows:
        if (
            address in pool
            and pool[address]["run"] == str(run.id)
            and score == Decimal(pool[address]["score"])
            and wallet
            and wallet.get("synced_revision") is not None
            and wallet["synced_revision"] == wallet.get("fill_revision")
            and holding
        ):
            samples[address] = holding

    previous = await session.scalar(
        select(SelectionFrame)
        .where(SelectionFrame.observed_at < frame.observed_at)
        .order_by(SelectionFrame.observed_at.desc(), SelectionFrame.id.desc())
        .limit(1)
    )
    churn = None
    if (
        previous
        and previous.fingerprint == digest(previous.state)
        and previous.effective_at <= previous.observed_at < frame.effective_at
        and all(previous.state.get(k) == frame.state[k] for k in ("engine", "policy", "network"))
    ):
        prior = {w for w, row in previous.state["sources"].items() if row["active"]}
        churn = {
            "entered": len(active - prior),
            "left": len(prior - active),
            "previous": previous.observed_at.isoformat(),
        }
    return {
        "windowDays": run.inputs["windowDays"],
        "slots": run.inputs["slots"],
        "eligible": len(pool),
        "churn": churn,
        "active": band(active, samples),
        "unselected": band(set(pool) - active, samples),
    }


async def evidence(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    now = datetime.now(UTC)
    latest = await session.scalar(
        select(ScoreRun).order_by(ScoreRun.completed_at.desc(), ScoreRun.id.desc()).limit(1)
    )
    frame = await session.scalar(
        select(SelectionFrame)
        .order_by(SelectionFrame.observed_at.desc(), SelectionFrame.id.desc())
        .limit(1)
    )
    recent = (await session.execute(RECENT, {"since": now - timedelta(days=1)})).one()
    members = selected = linked = activated = 0
    issues = []
    if not latest:
        issues.append("No score generation recorded")
    else:
        members, selected, linked, activated = (
            await session.execute(
                LINKS,
                {
                    "frame": frame.id if frame else None,
                    "run": latest.id,
                    "run_text": str(latest.id),
                },
            )
        ).one()
        if not members or latest.inputs.get("memberCount") != members:
            issues.append("Score membership not verified")
        if (
            not latest.cutoff_at <= latest.completed_at <= now
            or now - latest.completed_at
            > timedelta(seconds=2 * settings.scoring_round_interval_seconds)
        ):
            issues.append("Score generation stale or out of order")
        if (
            latest.policy != copy_policy_fingerprint(settings)
            or latest.inputs.get("network") != settings.hyperliquid_network
            or latest.inputs.get("engine") != COPY_ENGINE_VERSION
        ):
            issues.append("Scoring environment changed")
    if not frame:
        issues.append("No selection recorded")
    elif latest:
        if not latest.completed_at < frame.effective_at <= frame.observed_at <= now:
            issues.append("Selection clock does not match the latest generation")
        if (
            frame.fingerprint != digest(frame.state)
            or frame.state.get("policy") != latest.policy
            or frame.state.get("network") != settings.hyperliquid_network
            or frame.state.get("engine") != COPY_ENGINE_VERSION
        ):
            issues.append("Selection environment or fingerprint mismatch")
        if not selected or linked != selected or activated != selected:
            issues.append("Incomplete active selection links")
    return {
        "selection": await selection_summary(session, latest, frame)
        if not issues and latest and frame
        else None,
        "apiHistory": settings.decision_history_enabled,
        "apiTrials": settings.research_trials_enabled,
        "live": settings.live_trading_enabled,
        "accountsEnabled": settings.paper_trading_enabled and settings.paper_copy_enabled,
        "scoredAt": latest.completed_at.isoformat() if latest else None,
        "selectedAt": frame.observed_at.isoformat() if frame else None,
        "members": members,
        "selected": selected,
        "linked": linked,
        "activated": activated,
        "issues": issues,
        "decisions": recent.decisions,
        "clocks": recent.clocks,
        "books": recent.books,
        "historyBytes": int(recent.history_bytes),
        "databaseBytes": recent.database_bytes,
    }
