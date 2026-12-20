"""Opt-in, offline rehearsal of all weekly selections, tapes and review periods."""

import json
from decimal import Decimal
from io import StringIO

import pytest

from app.services.decision_history import canonical
from app.services.ranking_study import HOUR, WEEK
from app.services.research_replay import evaluate
from app.services.research_review import HOLDOUT, MIN_WEEKS, PRIMARY, RULES, TOTAL, review
from app.workers.research_worker import prepare, rows

from . import test_diversification_study as diversification
from . import test_ranking_study as ranking
from . import test_selection_study as selection
from .test_research_review import plan


@pytest.mark.parametrize("kind", ["A", "D", "E"])
def test_synthetic_forward_schedule(kind, monkeypatch):
    for fixture in (ranking, diversification, selection):
        monkeypatch.setattr(fixture, "STEP", RULES["intervalSeconds"] * 1000)
    previous = tape = None
    history = []
    for index in range(TOTAL):
        start = ranking.START + index * (WEEK + HOUR)
        header = ranking.header(start)
        if previous is not None:
            prepare(header, previous, tape, kind, Decimal(10))
        events = diversification.past(start) if kind == "D" else selection.trades(start)
        tape = StringIO("".join(canonical(event) + "\n" for event in events))
        current = json.loads(canonical(header))
        result = evaluate(current, lambda stream=tape: rows(stream), history)
        history.append(json.loads(canonical(result)))
        previous = current

    summary = review(dict(plan(), kind=kind, primary=PRIMARY[kind]), history)
    assert summary["verdict"] == "simplify"
    assert "limited_market_regimes" in summary["reasons"]
    assert ranking.POOL[0] not in canonical(summary["diagnostics"])
    for stage, count in (("validation", MIN_WEEKS), ("holdout", HOLDOUT)):
        data = summary["diagnostics"][stage]
        assert set(data) == ({"250", "1000", "10000"} if kind == "E" else {"1000"})
        for tier in data.values():
            assert tier["weeks"] == count
            assert tier["covered"] == tier["eligible"] == 21 * count
            assert tier["unselectedCovered"] == 11 * count
            for arm in tier["arms"].values():
                assert arm["complete"] == count and arm["transitions"] == count - 1
            if kind == "A":
                assert tier["random"]["valid"] == 1000 * count
