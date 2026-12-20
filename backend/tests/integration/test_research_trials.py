"""Only simulated data and the isolated integration database are used here."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.dependencies import db_session
from app.api.routes_research import router
from app.core.config import get_settings
from app.db.models import (
    AuditLog,
    PaperAttributionPoint,
    PaperTradingAccount,
    ResearchRecord,
    ResearchTrial,
)
from app.services.copy_policy import COPY_ENGINE_VERSION, copy_policy_fingerprint
from app.services.ranking_study import WEEK
from app.services.research_review import TOTAL
from app.services.research_trials import start
from app.workers import research_worker as worker
from tests.test_ranking_study import START, STEP, header
from tests.test_research_review import schedule
from tests.test_selection_study import trades

from . import test_paper_simulation as sim
from .test_rounding_study import config

pytestmark = pytest.mark.integration


def enabled():
    return config().model_copy(update={"research_trials_enabled": True})


def client(factory, settings):
    app = FastAPI()
    app.include_router(router)

    async def provide():
        async with factory() as session:
            yield session

    app.dependency_overrides[db_session] = provide
    app.dependency_overrides[get_settings] = lambda: settings
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def request(kind):
    return {"requestId": str(uuid4()), "kind": kind, "lossBudgetUsd": "35", "confirmed": True}


async def test_guardrails_and_idempotent_pair_cancellation(integration_sessionmaker):
    factory = integration_sessionmaker
    path = "/research/trials"
    async with factory.begin() as session:
        session.add(sim.account(enabled=True))
    for settings in (
        config(),
        enabled().model_copy(update={"live_trading_enabled": True}),
        enabled().model_copy(update={"decision_history_enabled": False}),
    ):
        async with client(factory, settings) as api:
            assert (await api.post(path, json=request("B"))).status_code == 403
    async with client(factory, enabled()) as api:
        data = request("C24")
        for patch in ({"confirmed": False}, {"kind": "live"}, {"lossBudgetUsd": 0}, {"days": 1}):
            assert (await api.post(path, json=data | patch)).status_code == 422
        a, b = await asyncio.gather(api.post(path, json=data), api.post(path, json=data))
        assert a.status_code == b.status_code == 200 and a.json() == b.json()
        row = a.json()
        assert set(row["accounts"]) == {"control", "timeout"}
        assert (await api.post(path, json=request("A"))).status_code == 409
        assert (await api.post(path, json=data | {"kind": "C72"})).status_code == 409
        listing = (await api.get(path)).json()
        assert listing["evidence"]["members"] == 0 and listing["evidence"]["issues"]
        assert listing["evidence"]["apiHistory"] and not listing["evidence"]["live"]
        assert not listing["liveEligible"] and listing["trials"] == [row]
        end = path + "/" + row["id"] + "/cancel"
        assert (await api.post(end)).json()["status"] == "cancelled"
        assert (await api.post(end)).status_code == 409
        assert (await api.post(path, json=data)).json()["status"] == "cancelled"
    async with factory() as session:
        accounts = list(await session.scalars(select(PaperTradingAccount)))
        assert len(accounts) == 3
        assert [a.key for a in accounts if a.enabled] == [sim.ACCOUNT]
        events = await session.scalars(
            select(AuditLog.action).where(AuditLog.action.like("research.%"))
        )
        assert sorted(events) == ["research.cancelled", "research.running"]


async def test_dashboard_only_claims_an_aligned_mark_for_both_accounts(integration_sessionmaker):
    settings = enabled()
    async with integration_sessionmaker.begin() as session:
        trial = await start(session, settings, uuid4(), "C72", Decimal(30))
        at = datetime.fromisoformat(trial.protocol["pairStart"])
        for i, spec in enumerate(trial.protocol["accounts"].values()):
            for minute in [5, 10 + i, 20]:
                session.add(
                    PaperAttributionPoint(
                        account_key=spec["key"],
                        balance_epoch=spec["epoch"],
                        observed_at=at + timedelta(minutes=minute),
                        boundary=False,
                        state={"equity": None if i and minute == 20 else "1000"},
                    )
                )
    async with client(integration_sessionmaker, settings) as api:
        report = (await api.get("/research/trials")).json()
        assert report["trials"][0]["observed"] == int(
            (at + timedelta(minutes=5)).timestamp() * 1000
        )


async def test_missing_evidence_stops_the_enrolled_pair_only(integration_sessionmaker, monkeypatch):
    factory = integration_sessionmaker
    settings = enabled()
    async with factory.begin() as session:
        trial = await start(session, settings, uuid4(), "B", Decimal(30))
        trial.progress = {**trial.progress, "due": 0}

    async def missing(*args, **kwargs):
        raise ValueError("Missing attribution history")

    monkeypatch.setattr(worker.paired_study, "export", missing)
    await worker.tick(factory, settings)
    async with factory() as session:
        saved = await session.get(ResearchTrial, trial.id)
        assert saved.status == "failed" and saved.result["verdict"] == "incomplete"
        assert not await session.scalar(
            select(PaperTradingAccount.key).where(PaperTradingAccount.enabled)
        )


async def test_worker_skips_trial_updated_between_snapshot_and_row_lock(
    integration_engine, integration_sessionmaker
):
    settings = enabled()
    identity = uuid4()
    async with integration_sessionmaker.begin() as session:
        trial = await start(session, settings, identity, "A", Decimal(35))
        next_progress = {**trial.progress, "due": worker.clock() + 60_000}

    class ContendedSession(AsyncSession):
        async def scalar(self, statement, *args, **kwargs):
            # Pin the snapshot before a competing worker commits and releases the row.
            await self.execute(select(ResearchTrial.id))
            async with integration_sessionmaker.begin() as other:
                running = await other.get(ResearchTrial, identity)
                running.progress = next_progress
            return await super().scalar(statement, *args, **kwargs)

    contended = async_sessionmaker(integration_engine, class_=ContendedSession)
    await worker.tick(contended, settings)
    await worker.tick(integration_sessionmaker, settings)
    async with integration_sessionmaker() as session:
        saved = await session.get(ResearchTrial, identity)
        assert saved.status == "running"
        assert saved.progress == next_progress
        assert not await session.scalar(select(ResearchRecord.trial_id))


async def test_tape_resumes_without_duplicate_sample_and_fails_closed(
    integration_sessionmaker, monkeypatch
):
    factory = integration_sessionmaker
    settings = enabled()
    identity = uuid4()
    async with factory.begin() as session:
        await start(session, settings, identity, "A", Decimal(35))

    async def frozen(*args, **kwargs):
        h = header(worker.clock() - 100)
        h["frame"].update(
            engine=COPY_ENGINE_VERSION,
            network=settings.hyperliquid_network,
            policy=copy_policy_fingerprint(settings),
        )
        return h

    calls = []

    async def observe(client, h, through, last, coins):
        calls.append(through)
        assert "BTC" in coins
        return {
            "since": through,
            "through": through + 10,
            "observed": through + 20,
            "wallets": {},
            "marks": {},
        }

    monkeypatch.setattr(worker, "freeze_study", frozen)
    monkeypatch.setattr(worker, "ranking_observation", observe)
    await worker.tick(factory, settings)
    await asyncio.gather(worker.tick(factory, settings), worker.tick(factory, settings))
    assert len(calls) == 1
    async with factory.begin() as session:
        trial = await session.get(ResearchTrial, identity)
        assert trial.progress["sequence"] == 1
        trial.progress = {**trial.progress, "due": 0}
    with pytest.raises(DBAPIError):
        async with factory.begin() as session:
            item = await session.get(ResearchRecord, (identity, 0, 1))
            item.payload = {"tampered": True}
    changed = settings.model_copy(update={"paper_copy_fee_rate": Decimal("0.001")})
    await worker.tick(factory, changed)
    async with factory() as session:
        trial = await session.get(ResearchTrial, identity)
        assert trial.status == "failed"
        assert not await session.scalar(select(PaperTradingAccount.key))


async def test_last_block_is_replayed_from_postgres_and_reviewed_once(
    integration_sessionmaker, monkeypatch
):
    factory = integration_sessionmaker
    settings = enabled()
    identity = uuid4()
    begin = START + (TOTAL - 1) * WEEK
    monkeypatch.setattr(worker, "clock", lambda: begin + WEEK + 1)
    async with factory.begin() as session:
        trial = await start(session, settings, identity, "A", Decimal("50"))
        state = {
            "history": schedule()[:-1],
            "index": TOTAL - 1,
            "end": begin + WEEK,
            "due": 0,
            "sequence": 0,
            "coins": ["BTC"],
            "observed": begin,
            "through": begin,
        }
        for row in state["history"]:
            row.update(variance="0.002", marketVariance="0.003")
        worker.store(session, trial, state, header(begin))
        for batch in trades(begin):
            if batch["through"] == state["end"]:
                break
            state.update(
                observed=batch["observed"], through=batch["through"], sequence=state["sequence"] + 1
            )
            worker.store(session, trial, state, batch)
        assert state["sequence"] == WEEK // STEP
        trial.progress = state
    await worker.tick(factory, settings)
    await worker.tick(factory, settings)
    async with factory() as session:
        saved = await session.get(ResearchTrial, identity)
        assert saved.status == "complete", saved.result
        assert saved.result["verdict"] == "simplify"
        assert "failed_holdout" in saved.result["reasons"]
        assert saved.progress["history"][-1]["closed"] == 10
        assert (
            len(
                list(
                    await session.scalars(
                        select(AuditLog).where(AuditLog.action == "research.complete")
                    )
                )
            )
            == 1
        )
