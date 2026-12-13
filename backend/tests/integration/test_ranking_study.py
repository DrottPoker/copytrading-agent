"""Studies A, D and E read frozen ranks without occupying any trading slots."""

from argparse import Namespace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.cli import ranking_study
from app.cli.decision_study import append, load
from app.core.config import Settings
from app.db.models import ScoreRun, ScoreRunMember, SelectionFrame
from app.services import selection_study
from app.services.decision_history import digest
from app.services.diversification_study import validate_plan
from app.services.ranking_study import HOUR, WEEK, eligibility, protocol
from tests.test_diversification_study import past
from tests.test_ranking_study import POOL, date

pytestmark = pytest.mark.integration


async def test_freeze_enrolls_every_rank_without_a_live_subscription(
    integration_sessionmaker, monkeypatch, tmp_path
):
    now = datetime.now(UTC)
    run = uuid4()
    pool = [f"0x{i:040x}" for i in range(24, 0, -1)]
    state = {
        "network": "testnet",
        "engine": "engine",
        "policy": "fixed",
        "sources": {},
        "eligible": {
            w: {"score": "90", "eligibleRank": i, "run": str(run)} for i, w in enumerate(pool, 1)
        },
    }
    async with integration_sessionmaker() as session:
        session.add(
            ScoreRun(
                id=run,
                operation_id="study",
                cutoff_at=now - timedelta(seconds=10),
                completed_at=now - timedelta(seconds=7),
                policy="fixed",
                inputs={"engine": "engine", "network": "testnet", "scoreIntervalSeconds": 300},
            )
        )
        await session.flush()
        for address in pool:
            session.add(
                ScoreRunMember(
                    run_id=run,
                    wallet_address=address,
                    score=90,
                    admission="eligible",
                    inputs={
                        "features": {"current_account_value_usd": "100"},
                        "wallet": {"synced_revision": 1, "fill_revision": 1},
                    },
                )
            )
        session.add(
            SelectionFrame(
                effective_at=now - timedelta(seconds=5),
                observed_at=now - timedelta(seconds=1),
                fingerprint=digest(state),
                state=state,
            )
        )
        await session.commit()
    monkeypatch.setattr(ranking_study, "get_sessionmaker", lambda _: integration_sessionmaker)
    monkeypatch.setattr(
        ranking_study,
        "get_settings",
        lambda: Settings(_env_file=None, hyperliquid_network="testnet"),
    )
    output = tmp_path / "rank.study.jsonl"
    args = Namespace(file=output, seed=19, interval_seconds=300)
    await ranking_study.enroll(args)
    header, batches, _ = load(output)
    assert not batches
    assert header["selected"] == pool[:10]
    assert header["ranking"]["ranked"] == pool
    assert len(header["members"]) == 24
    assert all(not eligibility(header, w) for w in pool)
    with pytest.raises(FileExistsError):
        await ranking_study.enroll(args)

    before = (header["start"] // HOUR - 1) * HOUR - WEEK
    header.update(
        start=before,
        end=before + WEEK,
        effective=date(before - 2000),
        observed=date(before - 1000),
        intervalMs=900000,
    )
    header["runs"][str(run)].update(completed=date(before - 3000), cutoff=date(before - 4000))
    rules = header["ranking"]
    header["ranking"] = protocol(
        header, fee_bps=Decimal(rules["feeBps"]), slippage_bps=Decimal(rules["slippageBps"])
    )
    prior = tmp_path / "past.study.jsonl"
    previous = append(prior, header)
    for row in past(before):
        if "wallets" in row:
            row["wallets"] = {
                w: row["wallets"][POOL[i]] if i < len(POOL) else {"issues": [], "fills": []}
                for i, w in enumerate(pool)
            }
        previous = append(prior, row, previous)
    args.file = tmp_path / "next.study.jsonl"
    args.diversification_history = prior
    args.selection_history = prior
    args.family_map = tmp_path / "families.ranking.json"
    args.family_map.write_text('{"' + pool[0] + '": "alpha"}', encoding="utf-8")
    args.interval_seconds = 900
    await ranking_study.enroll(args)
    enrolled, batches, _ = load(args.file)
    plan = validate_plan(enrolled)
    selection = selection_study.validate_plan(enrolled)
    assert selection["families"] == {pool[0]: "alpha"}
    assert selection["history"]["observations"] == plan["history"]["observations"]
    assert selection["tiers"]["1000"]["selected"]["score"] == pool[:10]
    assert len(selection["tiers"]["1000"]["scores"]) == 5
    assert not batches
    assert plan["clusters"][0]["members"] == pool[:4]
    assert Decimal(plan["cash"]) == Decimal("0.15")
    assert plan["history"]["manifest"] == digest(header)
    async with integration_sessionmaker() as session:
        assert (await session.scalar(select(SelectionFrame))).state == state
