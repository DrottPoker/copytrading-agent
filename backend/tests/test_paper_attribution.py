"""Position, execution and alternative-path accounting."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from app.cli.paper_attribution import run_branch
from app.core.config import Settings
from app.db.models import PaperPosition, PaperTradingAccount
from app.services.copy_decision import decision_expired
from app.services.copy_policy import (
    COPY_ENGINE_VERSION,
    copy_policy_fingerprint,
    copy_policy_settings,
)
from app.services.paper_attribution import curve_stats, reconcile, valuation
from app.services.paper_opportunities import execution_stats, lifecycles

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def at(seconds):
    return (NOW + timedelta(seconds=seconds)).isoformat()


def test_deadline_is_inclusive_and_missing_time_cannot_start_a_position():
    config = Settings(_env_file=None, trading_copy_max_decision_age_seconds=20)
    fill = {"timestampMs": int(NOW.timestamp() * 1000)}
    assert not decision_expired(fill, config, now=NOW + timedelta(seconds=20))
    assert decision_expired(fill, config, now=NOW + timedelta(milliseconds=20001))
    assert decision_expired({}, config)


def test_open_loss_outweighs_cash_gain_without_double_counting_fees():
    wallet = PaperTradingAccount(
        cash_balance_usd=D(1000), realized_pnl_usd=D(0), fee_usd=D(0), funding_usd=D(0)
    )
    start = valuation(wallet, [], {}, policy="old")
    wallet.cash_balance_usd = D(1020)
    wallet.realized_pnl_usd = D(25)
    wallet.funding_usd = D(-2)
    wallet.fee_usd = D(3)
    position = PaperPosition(
        coin="xyz:BTC",
        side="long",
        size=D(2),
        entry_price=D(100),
        margin_usd=D(50),
        source_wallet="a",
        origin_policy="old",
        source_retained_at=NOW,
    )
    end = valuation(wallet, [position], {"xyz:BTC": D(65)}, policy="new")
    assert end["equity"] == 950
    assert end["net"] == end["carried"] == end["retained"] == 130
    assert end["concentration"]["underlying"] == {"BTC": 1}
    result = reconcile(start, end)
    assert result and result["residual"] == 0 and result["return"] == D("-0.05")
    assert reconcile(start, valuation(wallet, [position], {}, policy="new")) is None


def test_drawdown_does_not_interpolate_a_gap():
    path = [(NOW + timedelta(hours=i), D(100 - i)) for i in range(25)]
    path.append((NOW + timedelta(hours=30), D(101)))
    stats = curve_stats(path, 3600)
    assert stats["worst24h"] == D("-0.24")
    assert stats["maxDrawdown"] == D("0.24")
    assert stats["underwaterSeconds"] == 23 * 3600
    assert stats["gaps"] == 1


def test_only_openings_count_and_late_scale_in_stays_in_one_lifecycle():
    base = {
        "source": "s",
        "side": "short",
        "coin": "BTC",
        "opening": False,
        "reason": None,
        "price": "99",
        "sourcePrice": "100",
        "size": "2",
        "request": "3",
        "execution": {"observedPrice": "99.5"},
    }
    rows = lifecycles(
        [
            dict(base, id="a", opening=True, action="skip", reason="paper_ioc_unfilled"),
            dict(base, id="b", action="add"),
            dict(base, id="c", action="reduce", price="102", request="2"),
            dict(base, id="d", action="skip", opening=True, reason="paper_account_disabled"),
        ]
    )
    stats = execution_stats(rows)
    assert [r["lifecycle"] for r in rows] == ["a", "a", "a", "d"]
    assert stats["openings"] == stats["filled"] == 1
    assert stats["partialExecutions"] == 1
    assert stats["shortfall"] == stats["arrivalDrift"] + stats["slippage"] == 6


def book(seconds, price):
    return {
        "exchange": int(NOW.timestamp() * 1000) + seconds * 1000,
        "received": at(seconds),
        "bids": [[str(price), "10"]],
        "asks": [[str(price), "10"]],
    }


def manifest():
    config = Settings(
        _env_file=None,
        trading_copy_market_price_cache_stale_seconds=10,
        live_trading_max_daily_loss_pct=D("0.01"),
    )
    policy = copy_policy_fingerprint(config)
    base = {
        "id": "a",
        "lifecycle": "a",
        "recorded": at(2),
        "coin": "BTC",
        "source": "alice",
        "side": "long",
        "opening": True,
        "action": "skip",
        "reason": "paper_ioc_unfilled",
        "plan": "open",
        "request": "1",
        "leverage": "5",
        "execution": {"observedPrice": "100"},
        "research": {"allocation": "0.2", "feeRate": "0.001"},
        "policy": policy,
        "nextBook": book(3, 100),
    }
    conflict = dict(
        base, id="b", recorded=at(4), source="bob", action="open", lifecycle="b", book=book(4, 100)
    )
    partial = dict(
        base,
        id="c",
        recorded=at(5),
        plan="close",
        opening=False,
        closeRatio="0.5",
        execution={"observedPrice": "110"},
        book=book(5, 110),
    )
    final = dict(
        partial,
        id="d",
        recorded=at(6),
        closeRatio="1",
        execution={"observedPrice": "90"},
        book=book(6, 90),
    )
    state = {"cash": "1000", "equity": "1000", "enabled": True, "inventory": []}
    return {
        "policies": {
            policy: {"engine": COPY_ENGINE_VERSION, "settings": copy_policy_settings(config)}
        },
        "points": [{"at": at(t), "policy": policy, "state": state} for t in (0, 10)],
        "events": [base, conflict, partial, final],
    }


def test_branch_replays_partial_exits_displacement_and_fees_without_mutating_the_account():
    data = manifest()
    before = deepcopy(data)
    result = run_branch(data, "a")
    assert result["displaced"] == [{"id": "b", "reason": "market_conflict"}]
    assert result["openPositions"] == 0
    assert result["difference"] == D("-0.2")
    assert run_branch(data, "a") == result
    assert data == before


def test_branch_never_prices_a_missing_or_late_book_from_source_profit():
    data = manifest()
    data["events"][0]["nextBook"] = None
    assert run_branch(data, "a")["difference"] is None
    data["events"][0]["nextBook"] = book(20, 100)
    assert run_branch(data, "a")["issue"] == "no_timely_followup"


def test_branch_marks_remaining_exposure_and_pauses_new_risk():
    data = manifest()
    point = deepcopy(data["points"][0])
    point.update(at=at(3.5))
    point["state"]["marks"] = {"BTC": "85"}
    data["points"].insert(1, point)
    data["events"][1]["coin"] = "ETH"
    result = run_branch(data, "a")
    assert result["displaced"] == [{"id": "b", "reason": "loss_pause"}]
    assert result["openPositions"] == 0
