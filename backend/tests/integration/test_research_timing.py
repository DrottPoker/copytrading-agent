"""One source position per observation, regardless of paper account count."""

from datetime import UTC, datetime, timedelta

import pytest

from app.db.models import PaperCopyFill, SourceTradeSyncState, WatchedWallet
from app.services import research_timing as timing

from . import test_paper_simulation as sim
from .test_research_trials import client
from .test_strategy_scoring import closed_trade

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def trade(index, duration, gain="1", source=sim.SOURCE):
    opened = timing.milliseconds(datetime.now(UTC) - timedelta(hours=5)) + index * 60000
    item = closed_trade(source, index, closed_at_ms=opened + duration, net_pnl=gain)
    item.duration_ms = duration
    item.opened_at_ms = opened
    return item


def decision(
    item,
    identity,
    *,
    account=sim.ACCOUNT,
    received=500,
    decided=2100,
    path="realtime",
    executed=False,
):
    at = timing.EPOCH + timedelta(milliseconds=item.opened_at_ms)
    trace = {
        "paperPath": path,
        "exchangeMs": item.opened_at_ms,
        "firstReceivedAt": (at + timedelta(milliseconds=received)).isoformat(),
        "decidedAt": (at + timedelta(milliseconds=decided)).isoformat(),
    }
    return PaperCopyFill(
        account_key=account,
        source_wallet=sim.SOURCE,
        source_fill_id=identity,
        coin=item.coin,
        side=item.side,
        action="open" if executed else "skip",
        filled_at=at,
        raw_payload={"opening": True, "trace": trace, "depth": {"asks": []} if executed else None},
    )


async def test_timing_uses_synced_sources_and_collapses_paper_accounts(integration_sessionmaker):
    fast, edge, slow = trade(1, 200, "3"), trade(2, 2000, "-1"), trade(3, 30000, "9")
    stale, disabled, archived = ("0x" + letter * 40 for letter in "abc")
    future = trade(5, 800)
    future.closed_at_ms = timing.milliseconds(datetime.now(UTC) + timedelta(days=1))
    async with integration_sessionmaker() as session:
        await sim.seed(
            session,
            sim.account(key="other"),
            fast,
            edge,
            slow,
            future,
            SourceTradeSyncState(wallet_address=sim.SOURCE),
            WatchedWallet(address=stale, fill_revision=2),
            WatchedWallet(address=disabled, enabled=False),
            WatchedWallet(address=archived, archived_at=datetime.now(UTC)),
            *(SourceTradeSyncState(wallet_address=s) for s in (disabled, stale, archived)),
            *(trade(i, 1000, source=s) for i, s in enumerate((disabled, stale, archived))),
            decision(fast, "fast", decided=2500, account="other"),
            decision(fast, "fast", decided=700),
            decision(edge, "edge", executed=True),
            decision(slow, "recovery", path="recovery"),
        )
    async with client(integration_sessionmaker, sim.settings()) as api:
        response = await api.get("/research/timing")
        assert response.status_code == 200 and sim.SOURCE not in response.text
        assert "other" not in response.text
        data = response.json()
        assert data["days"] == 7 and data["enabled"] == 2 and data["synced"] == 1
        assert data["sources"] == data["timedSources"] == 1
        assert data["closures"] == data["valid"] == 3 and not data["truncated"]
        assert data["holding"] == {"p50Ms": 2000, "p95Ms": 30000}
        assert next(t for t in data["thresholds"] if t["ms"] == 2000) == {
            "ms": 2000,
            "closed": 2,
            "positiveShare": 0.25,
        }
        assert data["matched"] == data["timed"] == data["beforeDecision"] == 2
        assert data["beforeReceipt"] == data["executed"] == data["withDepth"] == 1
        assert data["lateWithEntry"] == 1
        assert data["decision"] == {"p50Ms": 700, "p95Ms": 2100}
        assert data["processing"] == {"p50Ms": 200, "p95Ms": 1600}
        assert data["receipt"] == {"p50Ms": 500, "p95Ms": 500}
        for days in (0, 31):
            assert (await api.get(f"/research/timing?days={days}")).status_code == 422


async def test_timing_separates_missing_and_ambiguous_evidence(integration_sessionmaker):
    repeated, bad, tie, invalid = [trade(i, 1000, "-2") for i in range(4)]
    invalid.duration_ms = None
    other = trade(7, 1000, "-2")
    other.opened_at_ms = repeated.opened_at_ms
    other.closed_at_ms = repeated.closed_at_ms
    many = trade(5, 500, "-2")
    async with integration_sessionmaker() as session:
        await sim.seed(
            session,
            SourceTradeSyncState(wallet_address=sim.SOURCE),
            repeated,
            other,
            bad,
            tie,
            many,
            invalid,
            decision(repeated, "same"),
            decision(bad, "backwards", decided=35),
            decision(tie, "tie", decided=1000),
            decision(many, "one"),
            decision(many, "two"),
        )
        data = await timing.timing_report(session, 1)
        assert data["closures"] == 6 and data["valid"] == 5
        assert data["ambiguous"] == 3 and data["matched"] == 2
        assert data["missingClocks"] == data["timed"] == 1
        assert data["beforeDecision"] == 0
        assert all(t["positiveShare"] is None for t in data["thresholds"])


async def test_timing_handles_empty_and_truncated_windows(integration_sessionmaker, monkeypatch):
    async with integration_sessionmaker() as session:
        data = await timing.timing_report(session, 7)
        assert data["enabled"] == data["closures"] == data["timed"] == 0
        assert data["decision"]["p50Ms"] is None
        await sim.seed(
            session, SourceTradeSyncState(wallet_address=sim.SOURCE), trade(1, 500), trade(2, 2000)
        )
        monkeypatch.setattr(timing, "LIMIT", 1)
        data = await timing.timing_report(session, 30)
        assert data["truncated"] and data["valid"] == 1
        assert data["holding"]["p50Ms"] == 2000
