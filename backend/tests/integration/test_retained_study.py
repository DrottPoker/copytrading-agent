"""Paired timeout observations using isolated PostgreSQL and a simulated price feed."""

import json
from argparse import Namespace
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

import pytest
from sqlalchemy import select, update

from app.cli import paired_study as cli
from app.db.models import PaperPosition, PaperTradingAccount, WatchedWallet
from app.services import execution_trace, paired_study
from app.services.paired_report import report
from app.services.paired_study import RETAINED
from app.services.paper_risk_service import record_paper_equity_snapshots
from app.services.paper_trading_service import run_paper_retained_source_time_limits
from app.services.research_trials import pair_summary

from . import test_paper_simulation as sim
from .test_rounding_study import config, exercise

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("hours", [24, 72])
async def test_retained_pair_runs_through_actual_deadline(
    integration_sessionmaker, monkeypatch, tmp_path, capsys, hours
):
    factory = integration_sessionmaker
    monkeypatch.setattr(cli, "get_settings", config)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda _: factory)
    await cli.run(
        Namespace(command="start", balance_usd=D(1000), days=5, hours=hours), version=RETAINED
    )
    summary = json.loads(capsys.readouterr().out)
    started = datetime.fromisoformat(summary["start"])
    identity = UUID(summary["id"])
    async with factory.begin() as session:
        session.add(
            WatchedWallet(address=sim.SOURCE, enabled=True, copy_eligibility_started_at=started)
        )
        observed = datetime.now(UTC)
        for role in ("control", "timeout"):
            account = await session.get(PaperTradingAccount, summary["accounts"][role]["key"])
            assert (
                await exercise(session, account, observed, "open", "0", "10")
            ).processed_fills == 1
        with pytest.raises(ValueError, match="Unknown study"):
            await paired_study.export(session, identity)

    async def check(at):
        return await run_paper_retained_source_time_limits(
            factory, client=sim.MidsClient(), settings=config(), now=at
        )

    for t in range(1, 121):
        now = started + timedelta(hours=t)
        if t == 2:
            async with factory.begin() as session:
                await session.execute(
                    update(WatchedWallet).values(copy_eligibility_started_at=None)
                )
            assert await check(now) == 0
        if t == hours + 2:
            assert await check(now - timedelta(microseconds=1)) == 0
            monkeypatch.setattr(execution_trace, "utc_stamp", lambda at=now: at.isoformat())
            assert await check(now) == 1
            assert await check(now) == 0
        async with factory.begin() as session:
            await record_paper_equity_snapshots(
                session,
                mark_prices={"BTC": D(100 if t < hours + 2 else 90)},
                now=now,
                settings=config(),
            )
    async with factory() as session:
        remaining = list(await session.scalars(select(PaperPosition.account_key)))
        assert remaining == [summary["accounts"]["control"]["key"]]

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return started + timedelta(days=6)

    monkeypatch.setattr(paired_study, "datetime", Later)
    path = tmp_path / "pair.retained.json"
    await cli.run(Namespace(command="export", study=identity, file=path), version=RETAINED)
    capsys.readouterr()
    monkeypatch.setattr(
        cli, "get_settings", lambda: pytest.fail("Unexpected settings or network access")
    )
    await cli.run(Namespace(command="report", file=path), version=RETAINED)
    result = json.loads(capsys.readouterr().out)
    assert result["issues"] == []
    assert result["timeoutHours"] == hours
    assert result["protocolHash"] == summary["hash"]
    assert result["sourceParts"]["matched"] == 1
    assert result["timeout"]["forcedExecutions"] == result["timeout"]["forcedCompletions"] == 1
    public = pair_summary(f"C{hours}", result)
    assert public and public["observed"] and public["forcedCompletions"] == 1
    assert public["matched"] == 1 and sim.SOURCE not in str(public)
    assert result["timeout"]["maxExitDelaySeconds"] == 0
    assert D(result["timeout"]["retainedPositionHours"]) == hours
    assert D(result["control"]["retainedPositionHours"]) == 118
    assert D(result["timeout"]["retainedNotionalHoursUsd"]) == 20 * hours
    assert D(result["timeoutMinusControl"]["netReturn"]) == D("0.004")
    assert D(result["timeoutMinusControl"]["worst24h"]) == D("0.002")
    study = json.loads(path.read_text())["study"]
    with pytest.raises(ValueError, match="protocol"):
        report(study)

    def overdue_without_execution(account):
        account["events"].pop()
        held = account["points"][hours + 1]["state"]["inventory"][0]
        held["retained"] = started.isoformat()

    for mutate, issue in (
        (overdue_without_execution, "no_timeout_execution"),
        (
            lambda a: a["events"][-1]["trace"].update(simulatedAt=started.isoformat()),
            "invalid_timeout_clock",
        ),
        (lambda a: a["events"][-1]["research"].pop("retainedAt"), "missing_timeout_clock"),
        (lambda a: a["points"][3]["state"].pop("sourceActivity"), "missing_selection"),
        (
            lambda a: a["points"][3]["state"]["sourceActivity"].update({sim.SOURCE: True}),
            "different_selection",
        ),
        (lambda a: a["events"].pop(), "no_timeout_observed"),
    ):
        altered = deepcopy(study)
        mutate(altered["timeout"])
        invalid = report(altered, version=RETAINED)
        assert issue in invalid["issues"]
        assert invalid["timeoutMinusControl"] is None
    study["protocol"]["timeoutHours"] = 72 if hours == 24 else 24
    with pytest.raises(ValueError, match="retained_source_max_hold_hours"):
        report(study, version=RETAINED)


async def test_no_accounts_for_invalid_window_or_unknown_timeout(integration_sessionmaker):
    async with integration_sessionmaker.begin() as session:
        for hours, days in ((24, 1), (72, 3), (48, 7), (None, 7)):
            with pytest.raises(ValueError):
                await paired_study.start(
                    session, config(), D(1000), days, version=RETAINED, hours=hours
                )
        assert not await session.scalar(select(PaperTradingAccount))
