"""Two real paper paths, one frozen period and an offline comparison."""

import json
from argparse import Namespace
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

import pytest
from sqlalchemy import select

from app.cli import paired_study as cli
from app.db.models import PaperPosition, PaperTradingAccount
from app.services import paired_study
from app.services.copy_signal_service import ExecutionMarketPrices
from app.services.paired_report import report
from app.services.paper_attribution import sample
from app.services.paper_trading_service import apply_paper_fill_part
from app.services.research_trials import pair_summary

from . import test_paper_simulation as sim
from .test_paper_experiments import add_part

pytestmark = pytest.mark.integration


def config():
    return sim.settings(
        paper_copy_accounts=[],
        decision_history_enabled=True,
        paper_copy_equity_snapshot_seconds=3600,
        live_trading_min_order_notional_buffer_usd=D("0.1"),
    )


async def exercise(session, account, observed, name, before, size):
    fill = dict(
        sim.source_fill(name, timestamp=observed),
        size=size,
        _first_observed=observed,
        _mid=D(100),
        _fee_rate=D(0),
    )
    return await apply_paper_fill_part(
        session,
        account=account,
        allocation=sim.allocation(),
        fill=fill,
        part=add_part(held_before=before, size=size),
        source_account_state=replace(
            sim.source_state(holds=True),
            account_mode="default",
            collateral_token=0,
            size_decimals={"BTC": 3},
        ),
        source_perp_equity=D(10000),
        source_leverages={"BTC": D(10)},
        settings=config(),
        market_prices=ExecutionMarketPrices(prices={"BTC": D(100)}, sources={"BTC": "test"}),
        first_observed_at=observed,
        mark_prices={"BTC": D(100)},
    )


@pytest.mark.parametrize("crosses", [False, True])
async def test_pair_uses_real_decisions_and_same_clock(
    integration_sessionmaker, monkeypatch, tmp_path, capsys, crosses
):
    factory = integration_sessionmaker
    async with factory.begin() as session:
        session.add(sim.account(enabled=False))
    monkeypatch.setattr(cli, "get_sessionmaker", lambda settings: factory)
    monkeypatch.setattr(cli, "get_settings", config)
    await cli.run(Namespace(command="start", balance_usd=D(1000), days=1))
    summary = json.loads(capsys.readouterr().out)
    identity = UUID(summary["id"])
    end = datetime.fromisoformat(summary["end"])
    async with factory() as session:
        old = await session.get(PaperTradingAccount, sim.ACCOUNT)
        assert not old.enabled and not old.policy_fingerprint
        pair = [
            await session.get(PaperTradingAccount, summary["accounts"][r]["key"])
            for r in ("control", "waiting")
        ]
        assert all(a.enabled and a.copy_started_at == end - timedelta(days=1) for a in pair)
        with pytest.raises(ValueError, match="still open"):
            await paired_study.export(session, identity)
        signals = [("initial", "0", "2")]
        if crosses:
            signals.append(("cross", "2", "4"))
        for name, before, size in signals:
            observed = datetime.now(UTC)
            for account in pair:
                await exercise(session, account, observed, name, before, size)
            await session.commit()
        for account in pair:
            positions = list(
                await session.scalars(
                    select(PaperPosition).where(PaperPosition.account_key == account.key)
                )
            )
            assert len(positions) == int(account is pair[0] or crosses)
            for i in range(1, 26):
                mark = D(90 if i == 1 else 110)
                sample(
                    session,
                    account,
                    positions,
                    {"BTC": mark},
                    account.copy_started_at + timedelta(hours=i),
                )
        await session.commit()

    class AfterWindow(datetime):
        @classmethod
        def now(cls, tz=None):
            return end + timedelta(hours=2)

    monkeypatch.setattr(paired_study, "datetime", AfterWindow)
    path = tmp_path / "pair.rounding.json"
    await cli.run(Namespace(command="export", study=identity, file=path))
    capsys.readouterr()
    monkeypatch.setattr(
        cli, "get_settings", lambda: pytest.fail("Unexpected settings or network access")
    )
    await cli.run(Namespace(command="report", file=path))
    result = json.loads(capsys.readouterr().out)
    assert result["issues"] == []
    assert result["protocolHash"] == summary["hash"]
    assert result["sourceParts"]["matched"] == len(signals)
    assert result["entries"]["both"] == int(crosses)
    assert result["waiting"]["samples"] == 25
    assert result["waiting"]["waitedForMinimum"] == 1
    public = pair_summary("B", result)
    assert public and public["observed"] and public["enteredAfterWaiting"] == int(crosses)
    assert public["candidate"]["unfilled"] == int(not crosses)
    assert sim.SOURCE not in str(public)
    assert result["waiting"]["enteredAfterWaiting"] == int(crosses)
    assert result["waiting"]["unfilledAfterWaiting"] == int(not crosses)
    if not crosses:
        assert result["waiting"]["unfilledAtCutoff"] == 1
        assert result["entries"]["controlOnly"] == [[sim.SOURCE, "initial", 0]]
        assert D(result["waitingMinusControl"]["netReturn"]) == D("-0.00101")
        return
    assert result["waiting"]["enteredOnLaterFill"] == 1
    assert result["waiting"]["unfilledAtCutoff"] == 0
    assert result["waiting"]["meanOpeningToEntryMs"] >= 0
    assert D(result["waitingMinusControl"]["executedExcessUsd"]) == D("-6.1")
    assert D(result["waitingMinusControl"]["netReturn"]) == D("0.00019")
    assert D(result["waitingMinusControl"]["maxDrawdown"]) == D("0.00019")
    envelope = json.loads(path.read_text())
    study = envelope["study"]
    for change, issue in (
        (lambda a: a["events"][0].update(reason=None), "no_minimum_wait_observed"),
        (lambda a: a["events"].pop(), "different_source_inputs"),
        (lambda a: a["events"][0]["research"].update(sourceSize="55"), "different_source_inputs"),
        (lambda a: a["points"].pop(3), "unaligned_samples"),
        (lambda a: a["points"][0]["state"].update(inventory=[{}]), "invalid_baseline"),
        (lambda a: a["points"][-1]["state"].update(equity=None), "incomplete_window"),
        (lambda a: a["points"][4].update(policy="other"), "policy_changed"),
        (lambda a: a["funding"].append({"status": "pending", "amount": None}), "unsettled_funding"),
        (lambda a: a["events"][-1]["research"].update(sizing=None), "missing_sizing"),
        (lambda a: a["points"][4]["state"].update(copyStartedAt=None), "activation_changed"),
        (lambda a: a["events"].reverse(), "different_source_order"),
        (lambda a: a["events"][0]["trace"].update(firstReceivedAt=None), "missing_source_clock"),
        (
            lambda a: a["events"][-1]["research"]["sizing"].update(sourceScore="1"),
            "invalid_sizing_fingerprint",
        ),
    ):
        altered = deepcopy(study)
        change(altered["waiting"])
        diagnosis = report(altered)
        assert issue in diagnosis["issues"]
        assert diagnosis["waitingMinusControl"] is None
    study["protocol"]["accounts"]["waiting"]["rules"]["share_cross_market"] = True
    with pytest.raises(ValueError, match="Only wait_for_minimum"):
        report(study)
    path.write_text(json.dumps(envelope))
    with pytest.raises(ValueError, match="digest"):
        await cli.run(Namespace(command="report", file=path))


async def test_enrollment_rolls_back_both_accounts_on_failure(
    integration_sessionmaker, monkeypatch
):
    async def fail(*args, **kwargs):
        raise RuntimeError("no policy")

    monkeypatch.setattr(paired_study, "record_copy_policy", fail)
    with pytest.raises(RuntimeError, match="no policy"):
        async with integration_sessionmaker.begin() as session:
            await paired_study.start(session, config(), D(1000), 7)
    async with integration_sessionmaker() as session:
        assert not await session.scalar(select(PaperTradingAccount))
