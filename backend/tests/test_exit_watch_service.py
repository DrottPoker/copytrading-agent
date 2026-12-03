"""The exit watcher that follows retained sources without a realtime slot."""

from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.services.exit_watch_service import (
    ExitWatchState,
    WatchedPosition,
    exit_watch_interval_seconds,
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
    assert watch_pass.poll_requests == 4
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


def budget_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "hyperliquid_info_shared_budget_enabled": True,
        "hyperliquid_info_shared_weight_per_minute": 1100,
        "trading_copy_exit_watch_seconds": 5,
        "trading_copy_exit_watch_max_budget_share": 0.25,
    }
    return Settings(_env_file=None, **(values | overrides))  # type: ignore[arg-type]


@pytest.mark.parametrize("poll_requests", [0, 1, 11])
def test_the_watch_keeps_its_interval_while_the_polls_fit_their_budget_share(
    poll_requests: int,
) -> None:
    # A quarter of 1100 weight a minute covers 11 polls of weight 2 every 5 seconds.
    assert exit_watch_interval_seconds(
        poll_requests=poll_requests, settings=budget_settings()
    ) == pytest.approx(5)


def test_more_watched_sources_than_the_share_covers_stretch_the_interval() -> None:
    settings = budget_settings()

    # 40 polls a pass cost 80 weight; at 275 weight a minute a pass fits every 17.5 seconds.
    assert exit_watch_interval_seconds(poll_requests=40, settings=settings) == pytest.approx(
        80 * 60 / 275
    )
    # The polls then use exactly their share, however many sources are watched.
    for poll_requests in (12, 40, 400):
        interval = exit_watch_interval_seconds(poll_requests=poll_requests, settings=settings)
        assert poll_requests * 2 * 60 / interval == pytest.approx(275)


def test_the_interval_follows_the_budget_the_process_draws_from() -> None:
    shared = budget_settings(hyperliquid_info_shared_weight_per_minute=550)
    local = budget_settings(
        hyperliquid_info_shared_budget_enabled=False,
        hyperliquid_info_weight_per_minute=550,
    )
    unlimited = budget_settings(
        hyperliquid_info_shared_budget_enabled=False,
        hyperliquid_info_weight_per_minute=0,
    )

    assert exit_watch_interval_seconds(poll_requests=40, settings=shared) == pytest.approx(
        80 * 60 / 137.5
    )
    assert exit_watch_interval_seconds(poll_requests=40, settings=local) == pytest.approx(
        80 * 60 / 137.5
    )
    # Without a local budget the exchange's IP limit of 1200 a minute still bounds the polls.
    assert exit_watch_interval_seconds(poll_requests=40, settings=unlimited) == pytest.approx(
        80 * 60 / 300
    )


def test_a_larger_share_lets_the_watch_poll_more_often() -> None:
    assert exit_watch_interval_seconds(
        poll_requests=40,
        settings=budget_settings(trading_copy_exit_watch_max_budget_share=1),
    ) == pytest.approx(5)
