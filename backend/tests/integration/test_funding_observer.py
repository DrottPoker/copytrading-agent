import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.cli import funding_audit
from app.cli.funding_audit import check_archive, gaps
from app.db.models import PaperFundingExposure, PaperFundingHour, PaperRiskQuote
from app.services import paper_funding_observer as observer
from app.services.paper_recovery import recovery_health

from . import test_paper_simulation as sim

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
HOUR = datetime(2026, 1, 1, tzinfo=UTC)


class Clock:
    current = HOUR

    @classmethod
    def now(cls, tz):
        return cls.current


class Client:
    price = "10"

    async def meta_and_asset_ctxs(self, *, dex):
        if dex:
            raise TimeoutError
        return [
            {"universe": [{"name": "BTC"}, {"name": "ETH"}]},
            [{"oraclePx": self.price}, {"oraclePx": "222"}],
        ]


async def test_independent_observer_only_updates_newer_unchecked_held_hours(
    integration_sessionmaker, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=observer.__name__)
    sessions = integration_sessionmaker
    async with sessions() as session:
        await sim.seed(session, sim.position(), sim.position(coin="xyz:ABC"))
    client = Client()
    monkeypatch.setattr(observer, "datetime", Clock)
    for seconds, price in [(22, "10"), (14, "12"), (20, "11")]:
        Clock.current = HOUR - timedelta(seconds=seconds)
        client.price = price
        await observer.observe_markets(sessions, client, HOUR, 2)
    assert caplog.text.count("written=1 unchanged=0") == 2
    assert caplog.text.count("written=0 unchanged=1") == 1
    assert caplog.text.count("dex=xyz error=TimeoutError stage=request") == 3
    async with sessions.begin() as session:
        hour = (await session.scalars(select(PaperFundingHour))).one()
        assert hour.coin == "BTC" and hour.oracle == 12
        assert hour.observed_at == HOUR - timedelta(seconds=14)
        assert not await session.scalar(select(PaperRiskQuote))
        hour.checked_at = HOUR + timedelta(minutes=1)
    Clock.current = HOUR - timedelta(seconds=6)
    client.price = "13"
    await observer.observe_markets(sessions, client, HOUR, 2)
    async with sessions() as session:
        assert await session.scalar(select(PaperFundingHour.oracle)) == 12
    assert caplog.text.count("written=0 unchanged=1") == 2


async def test_observer_reports_missing_oracles_and_missed_windows(
    integration_sessionmaker, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=observer.__name__)
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position())
    monkeypatch.setattr(observer, "datetime", Clock)
    client = Client()
    client.price = "NaN"
    Clock.current = HOUR - timedelta(seconds=5)
    await observer.observe_markets(
        integration_sessionmaker, client, HOUR, 2, scheduled=HOUR - timedelta(seconds=6)
    )
    assert "lag_ms=1000.0 held=1" in caplog.text
    assert "missing_oracle" in caplog.text
    Clock.current = HOUR
    client.price = "12"
    await observer.observe_markets(integration_sessionmaker, client, HOUR, 2)
    assert "Funding outside window" in caplog.text
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(PaperFundingHour)) is None


async def test_funding_retry_uses_only_incomplete_dex_once_per_hour(
    integration_sessionmaker, monkeypatch
):
    class Intermittent(Client):
        def __init__(self):
            self.requested = []

        async def meta_and_asset_ctxs(self, *, dex):
            self.requested.append(dex)
            if dex is None:
                return await super().meta_and_asset_ctxs(dex=dex)
            if self.requested.count(dex) == 2:
                return [{"universe": [{"name": "xyz:ABC"}]}, [{"oraclePx": "33"}]]
            raise TimeoutError

    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position(), sim.position(coin="xyz:ABC"))
    monkeypatch.setattr(observer, "datetime", Clock)
    monkeypatch.setattr(observer, "RETRY_DELAY", timedelta(milliseconds=1))
    retried = set()
    client = Intermittent()
    for seconds in (22, 14):
        Clock.current = HOUR - timedelta(seconds=seconds)
        await observer.sample_with_retry(
            integration_sessionmaker,
            client,
            HOUR,
            2,
            scheduled=None,
            retried=retried,
            stop=asyncio.Event(),
        )
    assert retried == {"xyz"}
    assert client.requested.count(None) == 2
    assert client.requested.count("xyz") == 3
    async with integration_sessionmaker() as session:
        rows = (await session.execute(select(PaperFundingHour.coin, PaperFundingHour.oracle))).all()
        assert dict(rows) == {"BTC": 10, "xyz:ABC": 33}


async def test_funding_retry_never_runs_past_the_hour(integration_sessionmaker, monkeypatch):
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.position(coin="xyz:ABC"))
    monkeypatch.setattr(observer, "datetime", Clock)
    Clock.current = HOUR - timedelta(milliseconds=500)
    retried = set()
    await observer.sample_with_retry(
        integration_sessionmaker,
        Client(),
        HOUR,
        2,
        scheduled=None,
        retried=retried,
        stop=asyncio.Event(),
    )
    assert not retried


async def test_overdue_report_and_archive_require_matching_market_hour(integration_sessionmaker):
    async with integration_sessionmaker() as session:
        await sim.seed(session)
        for coin in ("BTC", "BTC", "xyz:ABC"):
            session.add(
                PaperFundingExposure(
                    position_id=uuid4(),
                    boundary=HOUR,
                    account_key=sim.ACCOUNT,
                    epoch=1,
                    source_wallet=sim.SOURCE,
                    coin=coin,
                    side="long",
                    size=Decimal(1),
                    status="pending",
                )
            )
        btc = PaperFundingHour(coin="BTC", boundary=HOUR, rate=Decimal("0.001"))
        session.add(btc)
        await session.flush()
        assert not await gaps(session, HOUR + timedelta(seconds=59))
        report = await gaps(session, HOUR + timedelta(minutes=1))
        assert [row["payments"] for row in report] == [2, 1]
        assert [row["missingRate"] for row in report] == [False, True]
        health = await recovery_health(session)
        assert health.pending_funding == health.missing_oracles == 3
        assert health.pending_funding_hours == health.missing_rates == 1
        btc.oracle = Decimal("10")
        for seconds, expected in [(31, False), (-1, False), (10, True)]:
            btc.observed_at = HOUR - timedelta(seconds=seconds)
            await session.flush()
            results = await check_archive(session, report)
            assert [r["archiveCandidate"] for r in results] == [expected, False]


async def test_read_only_audit_cli_round_trip(
    integration_sessionmaker, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(funding_audit, "get_sessionmaker", lambda: integration_sessionmaker)
    config = SimpleNamespace(hyperliquid_network="testnet")
    monkeypatch.setattr(funding_audit, "get_settings", lambda: config)
    await funding_audit.run(None)
    report = capsys.readouterr().out
    assert json.loads(report) == {"network": "testnet", "rows": []}
    path = tmp_path / "report.json"
    path.write_text(report, encoding="utf-8")
    await funding_audit.run(path)
    assert capsys.readouterr().out == report
    config.hyperliquid_network = "mainnet"
    with pytest.raises(ValueError, match="Network mismatch"):
        await funding_audit.run(path)
