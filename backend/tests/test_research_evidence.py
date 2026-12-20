from decimal import Decimal
from types import SimpleNamespace

from app.services.decision_history import holding_evidence
from app.services.research_evidence import band


def test_preselection_closes_use_valid_times_and_only_known_positive_gains():
    def trade(duration, gain, end=20000):
        return SimpleNamespace(
            status="closed",
            opened_at_ms=0 if duration is None else end - duration,
            closed_at_ms=end,
            duration_ms=duration,
            net_pnl_usd=Decimal(gain),
        )

    trades = SimpleNamespace(
        items=[
            trade(10000, 2),
            trade(10001, 6),
            trade(1, -3),
            trade(None, 20),
            trade(-1, 15),
            trade(1, 12, 21000),
            trade(1, 3, 21001),
        ]
    )
    item = holding_evidence(trades, 21000)
    assert band({"a", "b"}, {"a": item}) == {
        "wallets": 2,
        "covered": 1,
        "closed": 5,
        "timed": 3,
        "within10s": 2,
        "positiveShare": 0.25,
    }
    assert band({"b"}, {"a": item})["positiveShare"] is None
