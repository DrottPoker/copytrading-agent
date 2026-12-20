"""Paper quality reads use isolated accounts, snapshots and settlement inventory."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from app.api.routes_paper_trading import paper_quality
from app.db.models import (
    CopyPolicy,
    PaperAccountEquitySnapshot,
    PaperCopyFill,
    PaperFundingExposure,
    PaperTradingAccount,
)
from app.services import research_quality

from . import test_paper_simulation as sim
from .test_strategy_scoring import closed_trade

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_quality_matches_parts_without_exposing_sources(integration_sessionmaker):
    now = datetime.now(UTC) - timedelta(minutes=5)
    keys = [sim.ACCOUNT, "second"]
    async with integration_sessionmaker() as session:
        await sim.seed(session, sim.account(key="second"), sim.account(key="old", archived_at=now))
        session.add(
            CopyPolicy(
                fingerprint="stored", settings={}, engine_version="v1", first_app_version="test"
            )
        )
        for turn, key in enumerate(keys):
            account = await session.get(PaperTradingAccount, key)
            account.enabled = False
            account.balance_epoch = 2
            account.balance_reset_at = now - timedelta(hours=4)
            for identity, seq in [
                ("flip", 0),
                ("flip", 1),
                ("unknown", 0),
                ("other", 0),
                ("manual-close:1", 0),
                ("past", 0),
                ("epoch", 0),
            ]:
                trace = {
                    "paperPath": "realtime",
                    "firstReceivedAt": now.isoformat(),
                    "decidedAt": (now + timedelta(milliseconds=40)).isoformat()
                    if seq
                    else "damaged",
                }
                version = "v2" if identity == "other" and turn else "v1"
                payload = {
                    "trace": trace,
                    "diagnostics": {
                        "batch": {"id": "b"},
                        "accountTurn": turn,
                        "valuation": {
                            "coin": "ETH",
                            "stage": "before_risk",
                            "reason": "stale_mark",
                        },
                    },
                }
                if turn and identity != "unknown":
                    payload["diagnostics"]["engineVersion"] = version
                session.add(
                    PaperCopyFill(
                        account_key=key,
                        source_wallet=sim.SOURCE,
                        source_fill_id=identity,
                        balance_epoch=1 if identity == "epoch" else 2,
                        sequence_index=seq,
                        coin="BTC",
                        filled_at=now - timedelta(hours=5) if identity == "past" else now,
                        side="long",
                        source_size=1,
                        source_price=100,
                        action="close" if identity.startswith("manual") else "skip",
                        skipped_reason="paper_valuation_unavailable"
                        if seq and turn
                        else "target_position_reached",
                        raw_payload=payload,
                        policy_fingerprint=None if turn or identity == "unknown" else "stored",
                    )
                )
        for i, value in enumerate([100, 120, 90]):
            session.add(
                PaperAccountEquitySnapshot(
                    account_key=keys[0], recorded_at=now + timedelta(seconds=i), equity_usd=value
                )
            )
        session.add(
            PaperFundingExposure(
                position_id=uuid4(),
                account_key=keys[0],
                source_wallet=sim.SOURCE,
                epoch=2,
                coin="BTC",
                side="long",
                size=1,
                status="pending",
                boundary=now,
            )
        )
        await session.commit()
        data = jsonable_encoder(await paper_quality(session, 7, *keys))
        assert sim.SOURCE not in str(data)
        assert len(data["options"]) == 2
        a, b = data["accounts"]
        assert (a["parts"], a["signals"], a["closes"], a["excluded"]) == (4, 3, 1, 1)
        assert (a["timed"], a["p95Ms"]) == (1, 40)
        assert a["returnPct"] == -0.1 and a["drawdownPct"] == 0.25
        assert b["returnPct"] is None
        assert a["funding"] == {"pending": 1, "missingOracle": 1, "missingRate": 1}
        assert a["fundingOrigins"] == [
            {"engine": None, "path": "unknown", "enabled": 1, "unresolved": 1, "hours": 1}
        ]
        assert sum(group["parts"] for group in a["execution"]) == 4
        assert {group["engine"] for group in a["execution"]} == {"v1", None}
        assert not b["funding"]
        assert b["reasons"] == [["stale_mark / ETH / before_risk", 1]]
        pair = data["comparison"]
        assert pair["excluded"] == {"unknownVersion": 1, "differentVersion": 1}
        assert pair["versions"] == [
            {"engine": "v1", "matched": 2, "rightTechnical": 1, "different": 1, "leftEarlier": 2}
        ]
        with pytest.raises(HTTPException):
            await paper_quality(session, 7, keys[0], keys[0])
        with pytest.raises(HTTPException):
            await paper_quality(session, 7, "old", None)


async def test_quality_links_funding_and_distinguishes_a_reconstructed_close(
    integration_sessionmaker,
):
    at = datetime.now(UTC) - timedelta(hours=2)
    position = uuid4()
    async with integration_sessionmaker() as session:
        await sim.seed(session)
        session.add_all(
            [
                closed_trade(
                    sim.SOURCE, 1, closed_at_ms=int(at.timestamp() * 1000) + 100, net_pnl="1"
                ),
                PaperCopyFill(
                    account_key=sim.ACCOUNT,
                    source_wallet=sim.SOURCE,
                    source_fill_id="entry",
                    balance_epoch=1,
                    coin="BTC",
                    action="open",
                    filled_at=at,
                    side="long",
                    price=100,
                    source_price=99,
                    size=1,
                    raw_payload={
                        "positionId": str(position),
                        "requestedSize": "2",
                        "depth": {
                            "received": at.isoformat(),
                            "exchange": int(at.timestamp() * 1000),
                            "asks": [["100", "3"], ["101", "1"]],
                        },
                        "diagnostics": {"engineVersion": "v1", "sourceCheck": {"status": "open"}},
                        "trace": {
                            "paperPath": "realtime",
                            "firstReceivedAt": at.isoformat(),
                            "decidedAt": (at + timedelta(seconds=1)).isoformat(),
                        },
                    },
                ),
                PaperFundingExposure(
                    position_id=position,
                    account_key=sim.ACCOUNT,
                    source_wallet=sim.SOURCE,
                    epoch=1,
                    coin="BTC",
                    side="long",
                    size=1,
                    status="pending",
                    boundary=at + timedelta(hours=1),
                ),
            ]
        )
        await session.commit()
        data = (await paper_quality(session, 1, sim.ACCOUNT))["accounts"][0]
        (group,) = data["execution"]
        assert float(data["startingBalanceUsd"]) > 0
        assert group["bookEntries"] == 1 and float(group["medianDepthUsd"]) == 401
        assert group["partial"] == group["verifiedOpen"] == group["late"] == 1
        assert group["closedEvidence"] == 0 and group["p99Ms"] == 1000
        assert data["fundingOrigins"] == [
            {"engine": "v1", "path": "realtime", "enabled": 1, "unresolved": 1, "hours": 1}
        ]
        assert sim.SOURCE not in str(data) and str(position) not in str(data)


async def test_empty_and_truncated_quality(integration_sessionmaker, monkeypatch):
    async with integration_sessionmaker() as session:
        assert (await paper_quality(session))["accounts"] == []
        await sim.seed(session, sim.account(key="second"))
        for i in range(2):
            session.add(
                PaperCopyFill(
                    account_key=sim.ACCOUNT,
                    source_wallet=sim.SOURCE,
                    source_fill_id=str(i),
                    coin="BTC",
                    action="skip",
                    filled_at=datetime.now(UTC),
                    skipped_reason="new_reason",
                )
            )
        await session.commit()
        monkeypatch.setattr(research_quality, "LIMIT", 1)
        data = await paper_quality(session, 7, sim.ACCOUNT, "second")
        assert data["comparison"] is None
        a, b = data["accounts"]
        assert a["truncated"] and a["counts"] == {"unknown": 1}
        assert b["parts"] == 0 and b["p95Ms"] is None
