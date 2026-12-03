"""The exit watcher that follows retained sources without a realtime slot."""

import logging
from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.services.exit_watch_service import (
    MISSING_FILL_ATTEMPTS,
    ExitTrigger,
    ExitWatchState,
    SourceObservation,
    SourcePositions,
    WatchedPosition,
    exit_fills_missing,
    exit_trigger,
    exit_watch_interval_seconds,
    source_exit_detected,
    watch_source_exits,
)

LONG_10 = WatchedPosition(side="long", size=Decimal("10"))
LONG_4 = WatchedPosition(side="long", size=Decimal("4"))
SEEN_AT_MS = 1_780_000_000_000
NOW_MS = SEEN_AT_MS + 5_000


def observed(positions: SourcePositions, at_ms: int = SEEN_AT_MS) -> SourceObservation:
    return SourceObservation(positions=positions, observed_at_ms=at_ms)


def clearinghouse(*positions: tuple[str, str], time_ms: int | None = NOW_MS) -> dict[str, Any]:
    state: dict[str, Any] = {
        "assetPositions": [
            {"position": {"coin": coin, "szi": signed_size}} for coin, signed_size in positions
        ]
    }
    if time_ms is not None:
        state["time"] = time_ms
    return state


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


def test_only_a_reduced_position_has_a_fill_to_wait_for() -> None:
    before = observed({"BTC": LONG_10})
    reduced = observed({"BTC": LONG_4}, NOW_MS)
    new_market = observed({"BTC": LONG_10, "ETH": None}, NOW_MS)
    both = observed({"BTC": None, "ETH": LONG_10}, NOW_MS)

    # The fill of a reduction is no older than the last look before it.
    assert exit_trigger(before, reduced) == ExitTrigger(reduced, fills_since_ms=SEEN_AT_MS)
    assert exit_trigger(before, both) == ExitTrigger(both, fills_since_ms=SEEN_AT_MS)
    # A source or market new to the watch is caught up without one.
    assert exit_trigger(None, reduced) == ExitTrigger(reduced, fills_since_ms=None)
    assert exit_trigger(before, new_market) == ExitTrigger(new_market, fills_since_ms=None)
    assert exit_trigger(before, observed({"BTC": LONG_10}, NOW_MS)) is None


def test_the_fills_of_an_exit_are_missing_until_a_fetch_returns_one_from_after_it() -> None:
    exit_ = ExitTrigger(observed({"BTC": LONG_4}, NOW_MS), fills_since_ms=SEEN_AT_MS)
    first_watch = ExitTrigger(observed({"BTC": LONG_4}, NOW_MS), fills_since_ms=None)

    assert exit_fills_missing(exit_, latest_fill_time_ms=None)
    # Older fills the fetch stored say nothing about the exit.
    assert exit_fills_missing(exit_, latest_fill_time_ms=SEEN_AT_MS - 1)
    assert not exit_fills_missing(exit_, latest_fill_time_ms=SEEN_AT_MS)
    assert not exit_fills_missing(exit_, latest_fill_time_ms=SEEN_AT_MS + 2_000)
    assert not exit_fills_missing(first_watch, latest_fill_time_ms=None)


def test_an_exit_is_recorded_once_its_fills_are_in() -> None:
    state = ExitWatchState(observations={"0xsource": observed({"BTC": LONG_10})})
    trigger = ExitTrigger(observed({"BTC": LONG_4}, NOW_MS), fills_since_ms=SEEN_AT_MS)

    # A failed or cut off fetch keeps the exit, however often it happens.
    for _ in range(MISSING_FILL_ATTEMPTS + 2):
        assert not state.settle("0xsource", trigger, "failed")
        assert not state.settle("0xsource", trigger, "incomplete")
    assert state.observations["0xsource"] == observed({"BTC": LONG_10})

    assert state.settle("0xsource", trigger, "done")
    assert state.observations["0xsource"] == trigger.observation


def test_missing_fills_are_fetched_again_before_the_watch_gives_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = ExitWatchState(observations={"0xsource": observed({"BTC": LONG_10})})
    trigger = ExitTrigger(observed({"BTC": LONG_4}, NOW_MS), fills_since_ms=SEEN_AT_MS)

    with caplog.at_level(logging.WARNING, logger="app.services.exit_watch_service"):
        kept = [
            state.settle("0xsource", trigger, "missing") for _ in range(MISSING_FILL_ATTEMPTS - 1)
        ]
        assert kept == [False] * (MISSING_FILL_ATTEMPTS - 1)
        assert state.observations["0xsource"] == observed({"BTC": LONG_10})
        assert "found no fill" not in caplog.text

        # The last fetch records the exit, so the watch does not fetch forever.
        assert state.settle("0xsource", trigger, "missing")

    assert state.observations["0xsource"] == trigger.observation
    assert state.missing_fill_attempts == {}
    assert caplog.text.count("exit watch found no fill for the exit wallet=0xsource") == 1


def test_fills_that_arrive_or_a_source_that_leaves_reset_the_missing_count() -> None:
    state = ExitWatchState(
        observations={
            "0xlate": observed({"BTC": LONG_10}),
            "0xgone": observed({"BTC": LONG_10}),
        }
    )
    trigger = ExitTrigger(observed({"BTC": LONG_4}, NOW_MS), fills_since_ms=SEEN_AT_MS)
    state.settle("0xlate", trigger, "missing")
    state.settle("0xgone", trigger, "missing")
    assert state.missing_fill_attempts == {"0xlate": 1, "0xgone": 1}

    assert state.settle("0xlate", trigger, "done")
    state.retain(["0xlate"])

    assert state.missing_fill_attempts == {}
    assert set(state.observations) == {"0xlate"}


@pytest.mark.asyncio
async def test_the_watch_polls_each_dex_once_and_reports_exits() -> None:
    state = ExitWatchState(
        observations={
            "0xreduced": observed({"BTC": LONG_10}),
            "0xsteady": observed({"BTC": LONG_10, "xyz:GOLD": LONG_10}),
        }
    )
    client = FakeClient(
        {
            ("0xreduced", None): clearinghouse(("BTC", "4")),
            ("0xsteady", None): clearinghouse(("BTC", "10"), time_ms=NOW_MS + 40),
            ("0xsteady", "xyz"): clearinghouse(("xyz:GOLD", "10"), time_ms=NOW_MS + 10),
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
        "0xnew": ExitTrigger(observed({"ETH": None}, NOW_MS), fills_since_ms=None),
        "0xreduced": ExitTrigger(observed({"BTC": LONG_4}, NOW_MS), fills_since_ms=SEEN_AT_MS),
    }
    # A triggered source keeps its old observation until its fills are stored.
    assert state.observations["0xreduced"] == observed({"BTC": LONG_10})
    assert "0xnew" not in state.observations
    # An unchanged source is seen at the oldest of its states.
    assert state.observations["0xsteady"] == observed(
        {"BTC": LONG_10, "xyz:GOLD": LONG_10}, NOW_MS + 10
    )


@pytest.mark.asyncio
async def test_a_state_without_a_time_is_seen_when_its_request_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = ExitWatchState()
    client = FakeClient({("0xsource", None): clearinghouse(("BTC", "10"), time_ms=None)})
    monkeypatch.setattr("app.services.exit_watch_service.time.time", lambda: 1_780_000_123.456)

    watch_pass = await watch_source_exits(
        client=client,  # type: ignore[arg-type]
        state=state,
        markets_by_source={"0xsource": {"BTC"}},
    )

    assert watch_pass.triggered["0xsource"].observation.observed_at_ms == 1_780_000_123_456


@pytest.mark.asyncio
async def test_a_failed_poll_keeps_the_last_observation_and_sources_that_leave_are_forgotten() -> (
    None
):
    state = ExitWatchState(
        observations={
            "0xflaky": observed({"BTC": LONG_10}),
            "0xgone": observed({"BTC": LONG_10}),
        },
    )
    client = FakeClient({("0xflaky", None): RuntimeError("timeout")})

    watch_pass = await watch_source_exits(
        client=client,  # type: ignore[arg-type]
        state=state,
        markets_by_source={"0xflaky": {"BTC"}},
    )

    assert watch_pass.failed_sources == ("0xflaky",)
    assert watch_pass.triggered == {}
    assert state.observations == {"0xflaky": observed({"BTC": LONG_10})}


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
