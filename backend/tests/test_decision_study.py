"""Regression fixtures for the observation clock, missing evidence and inventory."""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.cli.decision_study import append, load
from app.services.decision_history import canonical
from app.services.decision_study import replay
from app.services.study_observer import observe


def fixture():
    member = {
        "inputs": {
            "features": {"current_account_value_usd": "1000"},
            "wallet": {"synced_revision": 1, "fill_revision": 1},
        }
    }
    study = {
        "schema": 1,
        "start": 1000,
        "end": 3000,
        "intervalMs": 1000,
        "frame": {"network": "testnet", "eligible": {"a": {"score": "91"}, "b": {"score": "81"}}},
        "selected": ["a"],
        "controls": ["b"],
        "members": {"a": member, "b": deepcopy(member)},
    }
    event = {
        "time": 1100,
        "id": "1",
        "coin": "BTC",
        "side": "B",
        "size": "2",
        "price": "100",
        "fee": "1",
        "startPosition": "0",
        "dir": "Open Long",
    }
    observed = {
        "issues": [],
        "fills": [event],
        "funding": [{"time": 1200, "id": "f", "coin": "BTC", "amount": "-1"}],
    }
    batch = {
        "since": 1000,
        "through": 2000,
        "observed": 2010,
        "marks": {"BTC": {"at": 1900, "received": 1950, "mark": "90"}},
        "wallets": {"a": observed, "b": deepcopy(observed)},
        "paperOrders": [{"time": 1110, "id": "order"}],
    }
    last = {
        "since": 1800,
        "through": 3000,
        "observed": 3010,
        "marks": {},
        "wallets": {w: {"issues": [], "fills": [], "funding": []} for w in "ab"},
    }
    return study, [batch, last]


def test_clock_hides_future_profit_and_late_receipts_and_marks_open_loss(tmp_path):
    study, batches = fixture()
    path = tmp_path / "test.study.jsonl"
    prev = append(path, study)
    for batch in batches:
        prev = append(path, batch, prev)
    header, rows, _ = load(path)
    before = replay(header, rows, as_of=3011)
    assert before["wallets"]["a"]["endEquity"] == "978"
    assert before["coverage"]["controls"]["meanReturn"] == "-0.022"
    assert before["paperOrders"] == [{"id": "order", "time": 1110}]
    late = replay(header, rows, as_of=3010)
    assert "incomplete_horizon" in late["wallets"]["a"]["issues"]
    assert late["coverage"]["selected"]["meanReturn"] is None
    original = canonical([header, before])
    future = deepcopy(batches[-1])
    future.update(through=5000, observed=5010)
    future["wallets"]["a"]["fills"] = [
        dict(
            batches[0]["wallets"]["a"]["fills"][0],
            id="2",
            time=4000,
            side="A",
            price="9999999999",
            dir="Close Long",
            startPosition="2",
        )
    ]
    future["paperOrders"] = [{"time": 4100, "id": "late"}]
    append(path, future, prev)
    header, rows, _ = load(path)
    assert canonical([header, replay(header, rows, as_of=3011)]) == original
    assert replay(header, rows, as_of=6000)["wallets"] == before["wallets"]
    path.write_text(path.read_text().replace("9999999999", "1"))
    with pytest.raises(ValueError, match="Damaged"):
        load(path)


def test_missing_and_late_quotes_do_not_become_zero_or_replace_a_pick():
    study, batches = fixture()
    batches[0]["marks"].clear()
    batches[1]["marks"] = {"BTC": {"at": 2990, "received": 3000, "mark": "120"}}
    batches[1]["wallets"].pop("b")
    result = replay(study, batches, as_of=3011)
    assert "missing_end_mark" in result["wallets"]["a"]["issues"]
    assert "source_unavailable" in result["wallets"]["b"]["issues"]
    assert all(
        group["evaluated"] == 0 and group["total"] == 1 for group in result["coverage"].values()
    )


def test_overlaps_deduplicate_and_conflicts_censor():
    study, batches = fixture()
    repeated = deepcopy(batches[0])
    repeated["observed"] = 2100
    rows = [batches[0], repeated, batches[1]]
    assert replay(study, rows, as_of=3011)["wallets"]["a"]["netPnl"] == "-22"
    repeated["wallets"]["a"]["fills"][0]["price"] = "55"
    result = replay(study, rows, as_of=3011)
    assert "conflicting_event" in result["wallets"]["a"]["issues"]
    assert result["coverage"]["selected"]["meanReturn"] is None


def test_preexisting_positions_incomplete_imports_and_gaps_are_reported():
    study, batches = fixture()
    study["members"]["a"]["inputs"]["wallet"]["fill_revision"] = 2
    batches[0]["wallets"]["a"]["fills"][0].update(startPosition="2", side="A", dir="Close Long")
    batches[1]["since"] = 2001
    result = replay(study, batches, as_of=3011)["wallets"]["a"]
    assert {
        "incomplete_import",
        "preexisting_position",
        "unmatched_exit",
        "observation_gap",
    } <= set(result["issues"])
    assert result["return"] is None


async def test_observer_keeps_frozen_controls_even_when_unavailable(monkeypatch):
    study, _ = fixture()

    class PublicReader:
        settings = SimpleNamespace(hyperliquid_network="testnet")

        async def user_fills_by_time(self, *, user, **kwargs):
            if user == "b":
                raise TimeoutError
            return [
                {
                    "tid": 10,
                    "coin": "BTC",
                    "side": "B",
                    "dir": "Open Long",
                    "time": 1050,
                    "startPosition": "0",
                    "px": "10",
                    "sz": "2",
                    "fee": "0.05",
                    "feeToken": "USDC",
                }
            ]

        async def user_funding(self, **kwargs):
            return [{"time": 1120, "delta": {"coin": "BTC", "usdc": "-1"}}]

        async def meta_and_asset_ctxs(self, **kwargs):
            raise TimeoutError

    monkeypatch.setattr("app.services.study_observer.clock", lambda: 2000)
    batch = await observe(PublicReader(), study, 1000, set())
    assert batch["wallets"]["a"]["fills"][0]["fee"] == Decimal("0.05")
    assert batch["wallets"]["a"]["funding"][0]["amount"] == Decimal("-1")
    assert batch["wallets"]["b"]["issues"] == ["source_unavailable"]
    assert batch["missingQuotes"] == ["BTC"]


def test_short_close_and_funding_are_signed_without_a_terminal_quote():
    study, batches = fixture()
    record = batches[0]["wallets"]["b"]
    record["fills"][0].update(side="A", dir="Open Short")
    record["funding"][0]["amount"] = "3"
    batches[1]["wallets"]["b"]["fills"] = [
        dict(
            record["fills"][0],
            id="2",
            time=2500,
            price="90",
            startPosition="-2",
            side="B",
            dir="Close Short",
        )
    ]
    batches[0]["inactive"] = {"b": "archived"}
    result = replay(study, batches, as_of=3011)
    assert result["wallets"]["b"]["endEquity"] == "1021"
    assert result["wallets"]["b"]["inactiveObservations"] == [{"at": 2010, "reason": "archived"}]
    assert result["controls"] == ["b"]
    assert result["scores"] == {"a": "91", "b": "81"}
