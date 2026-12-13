"""Paired weekly selection diagnostics with no exchange or database connection."""

from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from app.cli import ranking_study as cli
from app.cli.decision_study import append
from app.services.decision_history import canonical
from app.services.ranking_study import (
    HOUR,
    WEEK,
    evaluate,
    portfolio,
    protocol,
    replay_paths,
    report,
    validate,
)

START = HOUR * 500000
STEP = 900_000
POOL = [f"source-{i:02}" for i in range(1, 22)]


def date(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def header(start=START):
    study = {
        "schema": 1,
        "start": start,
        "end": start + WEEK,
        "seed": 7,
        "intervalMs": STEP,
        "effective": date(start - 2000),
        "observed": date(start - 1000),
        "selected": POOL[:10],
        "controls": POOL[10:],
        "frame": {
            "eligible": {w: {"run": "r", "eligibleRank": i} for i, w in enumerate(POOL, 1)},
            "network": "testnet",
            "engine": "v1",
            "policy": "p",
            "sources": {POOL[10]: {"active": True}},
        },
        "runs": {"r": {"completed": date(start - 3000), "policy": "p", "inputs": {"engine": "v1"}}},
        "members": {
            w: {
                "issues": [],
                "inputs": {
                    "wallet": {"synced_revision": 1, "fill_revision": 1},
                    "features": {"current_account_value_usd": "100"},
                },
            }
            for w in POOL
        },
    }
    study["ranking"] = protocol(study, fee_bps=D(5), slippage_bps=D(5))
    return study


def fill(at, closing=False):
    return {
        "time": at,
        "coin": "BTC",
        "id": "close" if closing else "open",
        "side": "A" if closing else "B",
        "size": "1",
        "startPosition": "1" if closing else "0",
        "dir": "Close Long" if closing else "Open Long",
        "price": "999999",
        "fee": "900",
    }


def batch(i, start=START, mark="100"):
    through = start + 5000 + i * STEP
    return {
        "since": start if i == 0 else through - STEP - 1000,
        "through": through,
        "observed": through + 10,
        "marks": {
            "BTC": {"mark": mark, "oracle": "100", "received": through + 3, "at": through + 2}
        },
        "wallets": {w: {"issues": [], "fills": []} for w in POOL},
    }


def week():
    batches = [batch(i) for i in range(WEEK // STEP)]
    batches[0]["wallets"][POOL[0]]["fills"] = [fill(START + 10)]
    batches[0]["marks"]["BTC"]["mark"] = "1"
    batches[1]["wallets"][POOL[0]]["fills"] = [fill(START + STEP, True)]
    batches[2]["marks"]["BTC"]["mark"] = "80"
    batches.append({"through": START + WEEK, "observed": START + WEEK + 1})
    return batches


def path(study, rows, wallet):
    paths, results, _ = replay_paths(study, rows)
    return paths[POOL.index(wallet)], results[wallet]


def test_freeze_is_deterministic_and_independent_of_active_selection():
    h = header()
    assert h["ranking"] == header()["ranking"]
    draws = h["ranking"]["draws"]
    assert len(draws) == 1000 and all(len(set(g)) == len(g) == 10 for g in draws)
    assert set().union(*draws) == set(range(21))
    assert draws != header(START + WEEK)["ranking"]["draws"]
    h["ranking"]["draws"][0] = [0] * 10
    with pytest.raises(ValueError, match="protocol"):
        validate(h)
    h = header()
    h["frame"]["eligible"].pop(POOL[0])
    h["frame"]["eligible"].pop(POOL[1])
    with pytest.raises(ValueError, match="20 eligible"):
        protocol(h, fee_bps=D(1), slippage_bps=D(1))


def test_offline_week_uses_next_prices_and_includes_cash_without_source_profit(
    tmp_path, monkeypatch
):
    h = header()
    batches = week()
    filename = tmp_path / "week.study.jsonl"
    prev = append(filename, h)
    for row in batches:
        prev = append(filename, row, prev)
    monkeypatch.setattr(
        cli, "get_settings", lambda: pytest.fail("Unexpected settings or network access")
    )
    data = cli.offline([filename])
    result = data["weeks"][0]
    assert result["topWallets"] == POOL[:10]
    assert result["nextWallets"] == POOL[10:20]
    assert result["activeOutsideTop"] == [POOL[10]]
    assert result["excluded"] == 0 and result["randomEvaluated"] == 1000
    assert D(result["wallets"][POOL[0]]["cost"]) == D("0.0018")
    assert D(result["top"]["return"]) == D("-0.02018")
    assert D(result["top"]["maxDrawdown"]) == D("0.02018")
    assert D(result["next"]["return"]) == 0
    assert D(result["topMinusNext"]["drawdownReduction"]) == D("-0.02018")
    expected = sum(0 in g for g in h["ranking"]["draws"]) * D("-0.02018") / 1000
    assert D(result["randomMean"]["return"]) == expected
    future = batch(0, START + WEEK, "1000000000")
    future["wallets"][POOL[0]]["fills"] = [fill(START + WEEK + 10)]
    append(filename, future, prev)
    assert canonical(cli.offline([filename])) == canonical(data)


def test_missing_wallet_never_changes_membership_or_promotes_a_lower_rank():
    h = header()
    rows = week()
    rows[2]["marks"].clear()
    metrics = evaluate(h, rows)
    assert metrics["topWallets"] == POOL[:10]
    assert metrics["top"] is metrics["randomMean"] is metrics["topMinusNext"] is None
    assert metrics["excludedShare"] == D(1) / 21
    assert metrics["exclusions"] == {"missing_or_stale_mark": 1}
    assert metrics["randomEvaluated"] == sum(0 not in g for g in h["ranking"]["draws"])
    assert metrics["next"]["return"] == 0


def test_missing_history_gap_overlap_or_mixed_settings_cannot_produce_a_comparison():
    h = header()
    h["members"][POOL[1]]["issues"] = ["stale_score"]
    assert path(h, week(), POOL[1])[1]["issues"] == ["stale_score"]
    assert evaluate(h, [batch(0), batch(3)])["exclusions"] == {"invalid_clock_or_gap": 21}
    assert evaluate(h, [batch(0)])["exclusions"] == {"incomplete_week": 21}
    with pytest.raises(ValueError, match="overlap"):
        report([(h, []), (h, [])])
    later = header(START + WEEK)
    later["ranking"]["seed"] = 9
    with pytest.raises(ValueError, match="differ"):
        report([(h, []), (later, [])])
    combined = report([(header(START + WEEK), []), (h, [])])
    assert combined["weeks"][0]["start"] == START
    assert combined["comparisons"]["topMinusNext"] == {"pairedWeeks": 0, "mean": None}


def test_drawdown_uses_the_portfolio_path_not_individual_bottoms():
    curves = [[D(1), D("0.5"), D(1)], [D(1), D("1.5"), D(1)]] + [[D(1)] * 3] * 8
    assert portfolio(curves, list(range(10))) == {"return": D(0), "maxDrawdown": D(0)}


def test_carry_is_ignored_and_duplicated_fills_do_not_double_a_trade():
    h = header()
    rows = week()
    first = rows[0]["wallets"][POOL[0]]
    first["fills"] = [fill(START + 1, True)]
    rows[1]["wallets"][POOL[0]]["fills"] = []
    values, details = path(h, rows, POOL[0])
    assert details["ignoredCarriedFills"] == 1 and values[-1] == 1
    event = fill(rows[0]["through"] - 500)
    first["fills"] = [event]
    rows[1]["wallets"][POOL[0]]["fills"] = [dict(event)]
    for i in range(1, 168):
        rows[4 * i]["rates"] = {str(START + i * HOUR): {"BTC": "0.001"}}
    _, details = path(h, rows, POOL[0])
    assert details["funding"] == D("-0.167")
    assert details["terminalNotional"] == 1 and details["sourceFills"] == 1
    assert details["return"] == D("-0.169")
    rows[4].pop("rates")
    assert path(h, rows, POOL[0])[1]["issues"] == ["missing_funding"]
    rows[1]["wallets"][POOL[0]]["fills"][0]["size"] = "2"
    assert path(h, rows, POOL[0])[1]["issues"] == ["conflicting_fill"]


async def test_observer_resumes_only_the_frozen_universe_without_database(tmp_path, monkeypatch):
    from contextlib import nullcontext

    h = header()
    filename = tmp_path / "week.study.jsonl"
    append(filename, h)
    calls = []

    async def read(client, study, since, coins):
        calls.append((since, set(coins)))
        data = batch(len(calls) - 1)
        data["wallets"][POOL[0]]["fills"] = [fill(START + 10)]
        return data

    monkeypatch.setattr(cli, "get_sessionmaker", lambda *_: pytest.fail("Unexpected DB connection"))
    monkeypatch.setattr(cli, "get_settings", lambda: None)
    monkeypatch.setattr(cli, "HyperliquidClient", lambda _: nullcontext())
    monkeypatch.setattr(cli, "clock", lambda: batch(len(calls) - 1)["observed"])
    from app.services import study_observer

    monkeypatch.setattr(study_observer, "clock", cli.clock)
    monkeypatch.setattr(study_observer, "observe", read)
    await cli.observe_week(filename, once=True)
    await cli.observe_week(filename, once=True)
    assert calls == [(START, set()), (START + 4000, {"BTC"})]


def test_inconsistent_fill_direction_and_stale_observation_are_not_trades():
    h = header()
    rows = week()
    rows[0]["wallets"][POOL[0]]["fills"][0]["dir"] = "Close Short"
    assert path(h, rows, POOL[0])[1]["issues"] == ["invalid_direction"]
    rows[0]["observed"] += STEP
    assert path(h, rows, POOL[0])[1]["issues"] == ["observation_gap"]


async def test_finished_week_closes_without_public_reads(tmp_path, monkeypatch):
    filename = tmp_path / "week.study.jsonl"
    prev = append(filename, header())
    for row in week()[:-1]:
        prev = append(filename, row, prev)
    monkeypatch.setattr(cli, "clock", lambda: START + WEEK + 1)
    monkeypatch.setattr(cli, "get_settings", lambda: pytest.fail("Unexpected client"))
    await cli.observe_week(filename, once=False)
    size = filename.stat().st_size
    await cli.observe_week(filename, once=False)
    assert filename.stat().st_size == size
    assert cli.offline([filename])["weeks"][0]["randomEvaluated"] == 1000


def test_depleted_short_stays_in_results_as_a_full_slot_loss():
    rows = week()
    rows[0]["wallets"][POOL[0]]["fills"][0].update(side="A", dir="Open Short")
    rows[1]["wallets"][POOL[0]]["fills"] = []
    rows[2]["marks"]["BTC"]["mark"] = "220"
    rows[3]["marks"]["BTC"]["mark"] = "1"
    result = evaluate(header(), rows)
    assert result["wallets"][POOL[0]]["depleted"]
    assert result["top"] == {"return": D("-0.1"), "maxDrawdown": D("0.1")}
    assert result["randomEvaluated"] == 1000


async def test_public_reads_share_quotes_and_skip_wallet_funding(monkeypatch):
    from types import SimpleNamespace

    from app.services import study_observer

    calls = []

    class Reader:
        settings = SimpleNamespace(hyperliquid_network="testnet")

        async def user_fills_by_time(self, *, user, **kwargs):
            calls.append(user)
            return []

        async def user_funding(self, **kwargs):
            pytest.fail("Source funding is not portfolio funding")

    async def quotes(self, client, coins, *, ttl):
        assert coins == {"BTC"}
        now = datetime.now(UTC)
        return {"BTC": SimpleNamespace(mark=D(91), oracle=D(90), source_at=now, received_at=now)}

    study = header()
    study["selected"].reverse()
    monkeypatch.setattr(study_observer.QuoteCache, "fetch", quotes)
    monkeypatch.setattr(study_observer, "clock", lambda: START + 10)
    data = await study_observer.observe(Reader(), study, START, {"BTC"})
    assert calls == sorted(POOL)
    assert data["marks"]["BTC"]["oracle"] == 90
    assert all(not row["issues"] for row in data["wallets"].values())
