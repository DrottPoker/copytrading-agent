"""Opt-in history cost probe on the disposable database with a synthetic market."""

import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from statistics import median
from time import perf_counter

import pytest
from sqlalchemy import select, text

from app.db.models import (
    PaperCopyFill,
    PaperFundingExposure,
    PaperFundingHour,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
)
from app.services import paper_trading_service as paper
from app.services import wallet_score_service
from app.services.paper_risk_service import apply_paper_funding, record_paper_equity_snapshots
from app.services.research_evidence import evidence
from app.services.research_quality import quality_report

from .test_paper_copy_activation import (
    SOURCE,
    NoFees,
    account,
    copy_market,  # noqa: F401
    settings,
    source_fill,
    stored_fill,
)
from .test_strategy_scoring import polled_wallet, wallet_fill

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("copy_market")]

SIZE = text("""
SELECT sum(pg_total_relation_size(t::regclass)) FROM unnest(ARRAY[
    'score_runs','score_run_members','selection_frames'
]) t
""")


def disposable_dump_ms() -> float:
    """Include Compose startup and compression, with no archive retained."""
    start = perf_counter()
    subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.test.yml",
            "exec",
            "-T",
            "postgres-test",
            "pg_dump",
            "-U",
            "copyagent_test",
            "-d",
            "copyagent_test",
            "-Fc",
        ],
        cwd=Path(__file__).resolve().parents[3],
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=60,
    )
    return (perf_counter() - start) * 1000


@pytest.mark.parametrize("history", [False, True], ids=["disabled", "enabled"])
async def test_history_cost_and_evidence_chain(integration_sessionmaker, history, monkeypatch):
    cfg = settings(
        live_trading_enabled=False,
        research_trials_enabled=False,
        paper_copy_accounts=[],
        decision_history_enabled=history,
        scoring_equity_enabled=False,
        scoring_current_drawdown_enabled=False,
        trading_copy_top_wallet_count=1,
        trading_copy_source_retain_rank=1,
        trading_copy_min_source_score=D(1),
    )
    calculate = wallet_score_service.calculate_wallet_score

    def fixed_score(metric, **kwargs):
        return replace(
            calculate(metric, **kwargs), score=D(91 if metric.wallet_address == SOURCE else 82)
        )

    monkeypatch.setattr(wallet_score_service, "calculate_wallet_score", fixed_score)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    async with integration_sessionmaker() as session:
        for i in range(133):
            address = SOURCE if i == 0 else f"0x{i:040x}"
            session.add_all(
                [
                    polled_wallet(address),
                    wallet_fill(
                        address, 1, direction="Open Long", price="1000", timestamp_ms=now_ms - 50000
                    ),
                    wallet_fill(
                        address,
                        2,
                        direction="Close Long",
                        price="1010",
                        timestamp_ms=now_ms - 10000,
                    ),
                ]
            )
        started = datetime.now(UTC) - timedelta(minutes=5)
        session.add_all([account(key=f"probe{i}", copy_started_at=started) for i in range(9)])
        await session.commit()
        durations = []
        for i in range(6):
            start = perf_counter()
            await wallet_score_service.recalculate_wallet_scores(
                session, settings=cfg, use_lock=False
            )
            allocations = await paper.refresh_copy_allocations(session, settings=cfg)
            await session.commit()
            if i == 0:
                before = await session.scalar(SIZE)
            else:
                durations.append((perf_counter() - start) * 1000)
        growth = int((await session.scalar(SIZE)) - before) / len(durations)
        assert allocations[SOURCE].active
        summary = await evidence(session, cfg)
        if history:
            assert summary["issues"] == [] and summary["linked"] == 1 and summary["members"] == 133
            assert summary["selection"]["active"]["covered"] == 1
            assert summary["selection"]["unselected"]["covered"] == 132
        else:
            assert not summary["members"] and summary["selection"] is None

        async def loaded(*args, **kwargs):
            return allocations

        monkeypatch.setattr(paper, "copy_allocations", loaded)
        now = datetime.now(UTC)
        trade = source_fill("observed", at=now)
        record = stored_fill(trade)
        record.received_at = now
        session.add(record)
        await session.commit()
        await paper.process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[trade],
            settings=cfg,
            first_observed_at_by_fill_id={"observed": now},
            client=object(),
            fee_schedule=NoFees(),
        )
        orders = list(await session.scalars(select(PaperCopyFill)))
        positions = list(await session.scalars(select(PaperPosition)))
        assert len(positions) == len(orders) == 9
        assert {o.raw_payload["positionId"] for o in orders} == {str(p.id) for p in positions}
        assert all(bool(o.raw_payload["depth"]) == history for o in orders)
        coverage = await evidence(session, cfg)
        assert coverage["decisions"] == coverage["clocks"] == 9
        assert coverage["books"] == (9 if history else 0)
        quality = await quality_report(session, 1, "probe0", "probe1")
        for report in quality["accounts"]:
            (group,) = report["execution"]
            assert group["entries"] == 1 and group["bookEntries"] == int(history)
            assert group["medianDepthUsd"] == (D(100000) if history else None)
        elapsed = [
            (datetime.fromisoformat(o.raw_payload["trace"]["decidedAt"]) - now).total_seconds()
            * 1000
            for o in orders
        ]
        # Advance the simulated feed to one complete funding boundary.
        due = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        session.add(
            PaperFundingHour(
                coin="BTC",
                boundary=due,
                oracle=100,
                rate=D("0.001"),
                observed_at=due - timedelta(seconds=1),
                checked_at=due,
            )
        )
        for p in positions:
            session.add(
                PaperFundingExposure(
                    position_id=p.id,
                    boundary=due,
                    account_key=p.account_key,
                    epoch=1,
                    source_wallet=p.source_wallet,
                    coin=p.coin,
                    side=p.side,
                    size=p.size,
                    status="pending",
                )
            )
        await session.commit()
        await apply_paper_funding(session, rates={}, due={}, now=due)
        await session.commit()
        assert (
            await record_paper_equity_snapshots(
                session, mark_prices={"BTC": D(101)}, now=due, settings=cfg
            )
            == 9
        )
        await session.commit()
        assert {p.position_id for p in await session.scalars(select(PaperFundingPayment))} == {
            p.id for p in positions
        }
        accounts = list(await session.scalars(select(PaperTradingAccount)))
        assert all(
            a.last_marked_at == due and a.funding_usd < 0 and not a.ledger_blocked_at
            for a in accounts
        )
        print(
            f"history={history} wallets=133 accounts=9 "
            f"score_and_selection_median_ms={median(durations):.1f} "
            f"history_bytes_per_pass={growth:.0f} last_decision_ms={max(elapsed):.1f} "
            f"funding_and_marks=9 disposable_dump_ms={disposable_dump_ms():.1f}"
        )
