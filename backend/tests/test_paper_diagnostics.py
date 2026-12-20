from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.services import paper_diagnostics as diag
from app.services.paper_risk_service import mark_issue
from app.services.risk_quotes import parse_contexts

NOW = datetime(2026, 12, 14, tzinfo=UTC)


def test_quote_classification_uses_the_same_clock_as_risk():
    q = parse_contexts(
        [{"universe": [{"name": "BTC", "maxLeverage": 20}]}, [{"markPx": "10"}]],
        dex="",
        dex_index=None,
        requested_at=NOW - timedelta(seconds=2),
        received_at=NOW,
    )["BTC"]
    assert mark_issue({"BTC"}, {"BTC": q}, 2, NOW) is None
    for quote, expected in [
        (None, "missing_quote"),
        (replace(q, mark=None), "missing_mark"),
        (replace(q, tiers=()), "missing_tiers"),
        (replace(q, source_at=NOW + timedelta(seconds=2)), "invalid_timestamps"),
        (replace(q, source_at=NOW - timedelta(seconds=3)), "stale_mark"),
    ]:
        issue = mark_issue({"BTC"}, {"BTC": quote} if quote else {}, 2, NOW)
        assert issue[:2] == ("BTC", expected)
        detail = diag.valuation(expected, "before_risk", "BTC", quote, NOW, 2)
        assert detail["requestedAt"] == (q.requested_at.isoformat() if quote else None)
        assert detail["receivedAt"] == (NOW.isoformat() if quote else None)
        if expected == "stale_mark":
            assert detail["sourceAt"] == (NOW - timedelta(seconds=3)).isoformat()
        assert detail["ageMs"] == (
            None if not quote else 3000 if expected == "stale_mark" else 2000
        )


def test_part_clocks_are_independent_snapshots(monkeypatch):
    stamps = iter([0, 1000000, 3500000, 4000000, 5000000])
    monkeypatch.setattr(diag, "monotonic_ns", lambda: next(stamps))
    first = diag.StageClock("positions")
    first.advance("risk")
    one = diag.diagnostics({"_part_clock": first})
    second = diag.StageClock("positions")
    two = diag.diagnostics({"_part_clock": second})
    assert one["partMs"] == {"positions": 1, "risk": 2.5}
    assert two["partMs"] == {"positions": 1}
    assert diag.diagnostics({})["partMs"] is None


def test_signal_identity_uses_wallet_and_fill_without_account_or_attempt():
    key = diag.signal_id("Wallet", "123")
    assert key and key == diag.signal_id("wallet", "123")
    assert key != diag.signal_id("other", "123")
    assert key != diag.signal_id("wallet", "124")
    assert diag.signal_id("wallet", "") is None
