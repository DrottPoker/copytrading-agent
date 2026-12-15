"""Resume the single dashboard trial from its last committed observation."""

import asyncio
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from tempfile import TemporaryFile
from typing import TextIO
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import ResearchRecord, ResearchTrial
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services import (
    diversification_study,
    paired_report,
    paired_study,
    research_replay,
    selection_study,
)
from app.services.decision_history import canonical, digest
from app.services.decision_study import freeze_study, number
from app.services.ranking_study import HOUR, WEEK, Row, conditions, cutoff, protocol, validate
from app.services.research_review import PRIMARY, RULES, TOTAL, review
from app.services.research_trials import PAIRS, environment, finish, unavailable
from app.services.study_observer import clock, ranking_observation
from app.services.trading_core import copy_min_order_notional_usd

logger = logging.getLogger(__name__)


def store(session: AsyncSession, trial: ResearchTrial, state: Row, payload: Row) -> None:
    data = json.loads(canonical(payload))
    fingerprint = digest([state.get("head"), state["index"], state["sequence"], data])
    session.add(
        ResearchRecord(
            trial_id=trial.id,
            week=state["index"],
            sequence=state["sequence"],
            payload=data,
            fingerprint=fingerprint,
        )
    )
    state["head"] = fingerprint


async def tape(
    session: AsyncSession, trial: ResearchTrial, index: int, stream: TextIO, expected: str
) -> Row:
    records = await session.stream_scalars(
        select(ResearchRecord)
        .where(ResearchRecord.trial_id == trial.id, ResearchRecord.week == index)
        .order_by(ResearchRecord.sequence)
        .execution_options(yield_per=32)
    )
    head = header = None
    sequence = 0
    async for record in records:
        if (
            record.sequence != sequence
            or digest([head, index, sequence, record.payload]) != record.fingerprint
        ):
            raise ValueError("Broken observation chain")
        if sequence:
            stream.write(canonical(record.payload) + "\n")
        else:
            header = record.payload
        head = record.fingerprint
        sequence += 1
    if header is None or head != expected:
        raise ValueError("Missing or truncated observations")
    return header


def rows(stream: TextIO) -> Iterator[Row]:
    stream.seek(0)
    for line in stream:
        yield json.loads(line)


def prepare(header: Row, previous: Row, stream: TextIO, kind: str, minimum: Decimal) -> None:
    if conditions(header) != conditions(previous):
        raise ValueError("Weekly scoring or execution policy changed")
    if kind == "D":
        evidence = diversification_study.history(header, previous, rows(stream))
        header["diversification"] = diversification_study.allocation(header, evidence)
    if kind == "E":
        header["selection"] = selection_study.freeze(header, previous, rows(stream), minimum, {})


async def open_week(
    session: AsyncSession, trial: ResearchTrial, state: Row, settings: Settings
) -> None:
    header = await freeze_study(
        session,
        start=datetime.now(UTC),
        horizon=timedelta(milliseconds=WEEK),
        interval=RULES["intervalSeconds"],
        controls=0,
        seed=RULES["seed"],
        ranked_universe=True,
    )
    header["ranking"] = protocol(
        header,
        fee_bps=settings.paper_copy_fee_rate * 10000,
        slippage_bps=settings.paper_copy_slippage_bps,
    )
    validate(header)
    if (
        header["ranking"]["network"] != trial.protocol["network"]
        or header["ranking"]["engine"] != trial.protocol["engine"]
        or header["ranking"]["policy"] != trial.protocol["policyHash"]
    ):
        raise ValueError("Selection engine, policy or network changed")
    if state["index"]:
        prior = state["history"][-1]
        if clock() - prior["end"] > 24 * HOUR:
            raise ValueError("Missing next selection frame")
        if cutoff(header) <= prior["closedAt"]:
            state["due"] = clock() + 30_000
            return
        with TemporaryFile(mode="w+t", encoding="utf-8") as file:
            previous = await tape(session, trial, state["index"] - 1, file, prior["head"])
            await asyncio.to_thread(
                prepare,
                header,
                previous,
                file,
                trial.protocol["kind"],
                copy_min_order_notional_usd(settings),
            )
    if clock() - header["start"] > header["intervalMs"]:
        raise ValueError("Enrollment exceeded the frozen interval")
    state.update(
        head=None,
        sequence=0,
        through=header["start"],
        observed=header["start"],
        end=header["end"],
        coins=["BTC"],
        due=clock(),
    )
    store(session, trial, state, header)


async def close_week(session: AsyncSession, trial: ResearchTrial, state: Row) -> None:
    await session.flush()
    with TemporaryFile(mode="w+t", encoding="utf-8") as file:
        header = await tape(session, trial, state["index"], file, state["head"])
        result = await asyncio.to_thread(
            research_replay.evaluate, header, lambda: rows(file), state["history"]
        )
    result.update(head=state["head"], closedAt=state["observed"])
    history = [*state["history"], json.loads(canonical(result))]
    if len(history) == TOTAL:
        state["history"] = history
        decision = await asyncio.to_thread(review, trial.protocol, history)
        trial.result = json.loads(canonical(decision))
    else:
        state.clear()
        state.update(index=len(history), history=history, due=clock(), sequence=0)


async def observe_week(
    session: AsyncSession, trial: ResearchTrial, state: Row, settings: Settings
) -> None:
    record = await session.get(ResearchRecord, (trial.id, state["index"], 0))
    if not record:
        raise ValueError("Missing enrollment")
    header = record.payload
    if clock() >= state["end"]:
        batch: Row = {"through": state["end"], "observed": clock()}
    else:
        if clock() - state["through"] > 2 * header["intervalMs"]:
            raise ValueError("Observation gap")
        coins = set(state["coins"])
        async with (
            asyncio.timeout(header["intervalMs"] / 1000),
            HyperliquidClient(settings) as client,
        ):
            batch = await ranking_observation(
                client, header, state["through"], state["observed"], coins
            )
        state["coins"] = sorted(coins)
        if batch["observed"] - batch["through"] > header["intervalMs"]:
            raise ValueError("Observation exceeded capacity")
    state.update(
        sequence=state["sequence"] + 1,
        through=batch["through"],
        observed=batch["observed"],
        due=min(state["end"], batch["through"] + header["intervalMs"]),
    )
    store(session, trial, state, batch)
    if batch["through"] == state["end"]:
        await close_week(session, trial, state)


async def paired_result(session: AsyncSession, trial: ResearchTrial) -> Row:
    p = trial.protocol
    version = PAIRS[p["kind"]]
    study = await paired_study.export(session, UUID(p["pairId"]), version=version)
    if digest(study["protocol"]) != p["pairHash"]:
        raise ValueError("Pair enrollment changed")
    result = await asyncio.to_thread(paired_report.report, study, version=version)
    role = "waiting" if p["kind"] == "B" else "timeout"
    comparison = result[role + "MinusControl"]
    reasons = result["issues"][:]
    difference = None
    loss = None
    if comparison:
        difference = number(comparison["netReturn" if role == "waiting" else "worst24h"])
        if number(result[role]["netReturn"]) <= 0:
            reasons.append("no_net_gain")
        if difference <= 0:
            reasons.append("no_primary_gain")
        peak = number(p["capitalUsd"])
        loss = Decimal(0)
        for point in study[role]["points"]:
            equity = number(point["state"]["equity"])
            peak = max(peak, equity)
            loss = max(loss, peak - equity)
        if loss > number(p["lossBudgetUsd"]):
            reasons.append("loss_budget_exceeded")
    return {
        "verdict": "incomplete" if not comparison else "simplify" if reasons else "continue_paper",
        "reasons": reasons + ["single_pair_diagnostic"],
        "difference": difference,
        "candidate": result[role]["netReturn"],
        "control": result["control"]["netReturn"],
        "lossUsd": loss,
        "report": result,
    }


async def advance(session: AsyncSession, trial: ResearchTrial, settings: Settings) -> None:
    p = trial.protocol
    if (
        digest(p) != trial.fingerprint
        or any(p[k] != v for k, v in environment(settings).items())
        or p["primary"] != PRIMARY[p["kind"]]
    ):
        raise ValueError("Frozen environment changed")
    if p["kind"] in PAIRS:
        result = await paired_result(session, trial)
        await finish(session, settings, trial, "complete", result)
        return
    state = dict(trial.progress)
    if "end" not in state:
        await open_week(session, trial, state, settings)
    else:
        await observe_week(session, trial, state, settings)
    trial.progress = state
    if trial.result:
        await finish(session, settings, trial, "complete", trial.result)


async def tick(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    if unavailable(settings):
        return
    async with factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        try:
            trial = await session.scalar(
                select(ResearchTrial)
                .where(ResearchTrial.status == "running")
                .with_for_update(skip_locked=True)
            )
        except DBAPIError as exc:
            # SKIP LOCKED cannot skip an update committed after our snapshot.
            if getattr(exc.orig, "sqlstate", None) != "40001":
                raise
            await session.rollback()
            return
        if not trial or trial.progress["due"] > clock():
            return
        try:
            async with session.begin_nested():
                await advance(session, trial, settings)
        except (ValueError, KeyError, TypeError, ArithmeticError, TimeoutError) as exc:
            await session.refresh(trial)
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            await finish(
                session, settings, trial, "failed", {"verdict": "incomplete", "reasons": [reason]}
            )


async def run(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    while True:
        try:
            await tick(factory, settings)
        except Exception as exc:
            logger.error("Research tick rolled back (%s). Retrying.", type(exc).__name__)
        await asyncio.sleep(10)
