"""Study A reads frozen rank order without occupying any trading slots."""

from argparse import Namespace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.cli import ranking_study
from app.cli.decision_study import load
from app.core.config import Settings
from app.db.models import ScoreRun, ScoreRunMember, SelectionFrame
from app.services.decision_history import digest
from app.services.ranking_study import eligibility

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
    async with integration_sessionmaker() as session:
        assert (await session.scalar(select(SelectionFrame))).state == state
