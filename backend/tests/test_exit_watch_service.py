"""The exit watcher that follows retained sources without a realtime slot."""

from decimal import Decimal
from typing import Any

import pytest

from app.services.exit_watch_service import (
    ExitWatchState,
    WatchedPosition,
    source_exit_detected,
    watch_source_exits,
)

LONG_10 = WatchedPosition(side="long", size=Decimal("10"))


def clearinghouse(*positions: tuple[str, str]) -> dict[str, Any]:
    return {
        "assetPositions": [
            {"position": {"coin": coin, "szi": signed_size}} for coin, signed_size in positions
        ]
    }


class FakeClient:
    def __init__(self, states: dict[tuple[str, str | None], Any]) -> None:
        self.states = states
        self.requests: list[tuple[str, str | None]] = []

    async def clearinghouse_state(self, *, user: str, dex: str | None = None) -> dict[str, Any]:
        self.requests.append((user, dex))
        state = self.states[(user, dex)]
        if isinstance(state, Exception):
            raise state
        return state


def test_a_source_new_to_the_watch_is_caught_up_once() -> None:
    assert source_exit_detected(None, {"BTC": LONG_10})


@pytest.mark.parametrize(
    ("current", "exited"),
    [
        (LONG_10, False),
        (WatchedPosition(side="long", size=Decimal("12")), False),
        (WatchedPosition(side="long", size=Decimal("4")), True),
        (WatchedPosition(side="short", size=Decimal("10")), True),
        (None, True),
    ],
)
def test_only_a_shrinking_closing_or_flipping_position_is_an_exit(
    current: WatchedPosition | None,
    exited: bool,
) -> None:
    assert source_exit_detected({"BTC": LONG_10}, {"BTC": current}) is exited


def test_a_copied_market_new_to_the_watch_counts_as_an_exit_to_check() -> None:
    assert source_exit_detected({"BTC": LONG_10}, {"BTC": LONG_10, "ETH": None})


def test_a_source_that_was_already_flat_does_not_trigger_again() -> None:
    assert not source_exit_detected({"BTC": None}, {"BTC": None})


@pytest.mark.asyncio
async def test_the_watch_polls_each_dex_once_and_reports_exits() -> None:
    state = ExitWatchState(
        observations={
            "0xreduced": {"BTC": LONG_10},
            "0xsteady": {"BTC": LONG_10, "xyz:GOLD": LONG_10},
        }
    )
    client = FakeClient(
        {
            ("0xreduced", None): clearinghouse(("BTC", "4")),
            ("0xsteady", None): clearinghouse(("BTC", "10")),
            ("0xsteady", "xyz"): clearinghouse(("xyz:GOLD", "10")),
            ("0xnew", None): clearinghouse(),
        }
    )

    watch_pass = await watch_source_exits(
        client=client,  # type: ignore[arg-type]
        state=state,
        markets_by_source={
            "0xreduced": {"BTC"},
            "0xsteady": {"BTC", "xyz:GOLD"},
            "0xnew": {"ETH"},
        },
    )

    assert sorted(client.requests, key=lambda request: (request[0], request[1] or "")) == [
        ("0xnew", None),
        ("0xreduced", None),
        ("0xsteady", None),
        ("0xsteady", "xyz"),
    ]
    assert watch_pass.watched_sources == ("0xnew", "0xreduced", "0xsteady")
    assert watch_pass.triggered == {
        "0xnew": {"ETH": None},
        "0xreduced": {"BTC": WatchedPosition(side="long", size=Decimal("4"))},
    }
    # A triggered source keeps its old observation until its fills are stored.
    assert state.observations["0xreduced"] == {"BTC": LONG_10}
    assert "0xnew" not in state.observations
    assert state.observations["0xsteady"] == {"BTC": LONG_10, "xyz:GOLD": LONG_10}


@pytest.mark.asyncio
async def test_a_failed_poll_keeps_the_last_observation_and_sources_that_leave_are_forgotten() -> (
    None
):
    state = ExitWatchState(
        observations={"0xflaky": {"BTC": LONG_10}, "0xgone": {"BTC": LONG_10}},
    )
    client = FakeClient({("0xflaky", None): RuntimeError("timeout")})

    watch_pass = await watch_source_exits(
        client=client,  # type: ignore[arg-type]
        state=state,
        markets_by_source={"0xflaky": {"BTC"}},
    )

    assert watch_pass.failed_sources == ("0xflaky",)
    assert watch_pass.triggered == {}
    assert state.observations == {"0xflaky": {"BTC": LONG_10}}
