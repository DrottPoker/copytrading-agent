from datetime import UTC, datetime, timedelta

from app.services.copy_health import decision_latencies
from app.services.worker_runtime import WorkerRuntimeState


def test_latency_splits_recovery_and_flags_missing_or_reversed_clocks() -> None:
    start = datetime.now(UTC)

    def trace(seconds: int, path: str = "realtime") -> dict[str, str]:
        return {
            "firstReceivedAt": start.isoformat(),
            "decidedAt": (start + timedelta(seconds=seconds)).isoformat(),
            "paperPath": path,
        }

    samples, unknown = decision_latencies(
        [
            *[trace(i) for i in range(1, 21)],
            trace(-1),
            trace(85, "recovery"),
            {"paperPath": "retry"},
            {"paperPath": "realtime", "firstReceivedAt": "bad"},
            {},
            None,
        ]
    )
    assert samples["realtime"].p95_ms == 19000
    assert samples["realtime"].p50_ms == 10000
    assert samples["realtime"].p99_ms == 20000
    assert samples["realtime"].invalid == 2
    assert samples["recovery"].p95_ms == 85000
    assert samples["retry"].p95_ms is None and samples["retry"].invalid == 1
    assert unknown == 2


def test_outage_covers_failed_reconnects_until_all_wallets_acknowledge() -> None:
    state = WorkerRuntimeState(role="trading", capabilities=())
    state.mark_realtime_subscription_disconnected("session_expired")
    began = state.disconnected_at
    state.mark_realtime_subscription_connecting(["a"])
    state.mark_realtime_subscription_disconnected("ack_timeout")
    assert state.disconnected_at == began and state.last_disconnect_reason == "session_expired"
    state.mark_realtime_subscription_connecting(["a", "b"])
    state.mark_realtime_subscription_acknowledged("a")
    assert state.last_recovery_seconds is None
    state.mark_realtime_subscription_acknowledged("b")
    assert state.last_recovery_seconds is not None and state.disconnected_at is None
