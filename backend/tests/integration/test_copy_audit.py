from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.cli.copy_audit import report
from app.db.models import PaperCopyFill
from app.services.decision_history import digest

from .test_paper_copy_activation import ACCOUNT, SOURCE, seed, source_fill, stored_fill
from .test_strategy_scoring import closed_trade

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_reconstructed_close_is_not_proof_of_visibility(integration_sessionmaker):
    now = datetime.now(UTC)
    received = now - timedelta(seconds=5)
    close = stored_fill(
        source_fill(
            "end", at=now - timedelta(seconds=3), direction="Close Long", start_position="1"
        )
    )
    async with integration_sessionmaker() as session:
        await seed(
            session, close, closed_trade(SOURCE, 1, closed_at_ms=close.timestamp_ms, net_pnl="1")
        )
        for index, end in enumerate((now.isoformat(), "damaged")):
            session.add(
                PaperCopyFill(
                    account_key=ACCOUNT,
                    source_wallet=SOURCE,
                    source_fill_id=str(index),
                    coin="BTC",
                    action="open",
                    side="long",
                    sequence_index=0,
                    filled_at=received,
                    raw_payload={
                        "trace": {"firstReceivedAt": received.isoformat(), "decidedAt": end}
                    },
                )
            )
        await session.commit()
    async with integration_sessionmaker() as session:
        result = await report(session, received, now + timedelta(minutes=1))
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
    assert result.pop("digest") == digest(result)
    (entries,) = result["entries"]
    assert entries["parts"] == 2 and entries["unclassified"] == 1
    assert entries["received_before"] == entries["late_positions"] == 1
    assert entries["visible_close_violations"] == 0
    (timing,) = result["timing"]
    assert timing["timed"] == 1 and timing["decision_seconds"] == [5, 5, 5]
    assert SOURCE not in str(result)
