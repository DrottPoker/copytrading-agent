import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations import hyperliquid_ws_client
from app.integrations.hyperliquid_ws_client import (
    WAKEUP,
    HyperliquidWebSocketError,
    UserFillsSubscriptions,
    receive_messages,
    receive_until_stop,
    stream_user_fills,
    user_fills_subscription_wallet,
)


class BlockingWebSocket:
    def __init__(self) -> None:
        self.receive_started = asyncio.Event()
        self.receive_cancelled = False

    async def recv(self) -> str:
        self.receive_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.receive_cancelled = True
            raise
        return "never"


class ScriptedWebSocket:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self.messages = [json.dumps(message) for message in messages]
        self.sent: list[dict[str, object]] = []

    async def send(self, value: str) -> None:
        self.sent.append(json.loads(value))

    async def recv(self) -> str:
        return self.messages.pop(0)


class ScriptedConnection:
    def __init__(self, websocket: Any) -> None:
        self.websocket = websocket

    async def __aenter__(self) -> Any:
        return self.websocket

    async def __aexit__(self, *_args: object) -> None:
        return None


@pytest.mark.asyncio
async def test_receive_until_stop_cancels_pending_intake() -> None:
    websocket = BlockingWebSocket()
    stop_event = asyncio.Event()
    receive_task = asyncio.create_task(
        receive_until_stop(
            websocket,
            stop_event=stop_event,
            timeout_seconds=30,
        )
    )
    await websocket.receive_started.wait()

    stop_event.set()
    result = await asyncio.wait_for(receive_task, timeout=1)

    assert result is None
    assert websocket.receive_cancelled is True


@pytest.mark.asyncio
async def test_receive_until_stop_returns_on_a_wakeup_and_cancels_pending_intake() -> None:
    websocket = BlockingWebSocket()
    wakeup = asyncio.Event()
    receive_task = asyncio.create_task(
        receive_until_stop(
            websocket,
            stop_event=asyncio.Event(),
            timeout_seconds=30,
            wakeup=wakeup,
        )
    )
    await websocket.receive_started.wait()

    wakeup.set()
    result = await asyncio.wait_for(receive_task, timeout=1)

    assert result is WAKEUP
    assert websocket.receive_cancelled is True


def test_user_fills_subscription_wallet_requires_confirmed_subscription() -> None:
    assert (
        user_fills_subscription_wallet(
            {
                "channel": "subscriptionResponse",
                "data": {
                    "method": "subscribe",
                    "subscription": {"type": "userFills", "user": "0xABC"},
                },
            }
        )
        == "0xabc"
    )
    assert (
        user_fills_subscription_wallet(
            {
                "channel": "subscriptionResponse",
                "data": {
                    "method": "subscribe",
                    "subscription": {"type": "allMids"},
                },
            }
        )
        is None
    )


def test_user_fills_snapshot_also_proves_active_subscription() -> None:
    assert (
        user_fills_subscription_wallet(
            {
                "channel": "userFills",
                "data": {"user": "0xABC", "fills": [], "isSnapshot": True},
            }
        )
        == "0xabc"
    )


@pytest.mark.asyncio
async def test_stream_user_fills_reports_acknowledged_wallet_once(monkeypatch) -> None:
    websocket = ScriptedWebSocket(
        [
            {
                "channel": "subscriptionResponse",
                "data": {
                    "method": "subscribe",
                    "subscription": {"type": "userFills", "user": "0xABC"},
                },
            }
        ]
    )
    monkeypatch.setattr(
        hyperliquid_ws_client.websockets,
        "connect",
        lambda *_args, **_kwargs: ScriptedConnection(websocket),
    )
    stop_event = asyncio.Event()
    acknowledged: list[str] = []

    async def on_subscribed(wallet_address: str) -> None:
        acknowledged.append(wallet_address)

    async def on_message(_message: dict[str, object]) -> None:
        stop_event.set()

    await stream_user_fills(
        settings=SimpleNamespace(hyperliquid_ws_url="wss://example.test/ws"),
        subscriptions=UserFillsSubscriptions(["0xABC"]),
        on_message=on_message,
        on_subscribed=on_subscribed,
        stop_event=stop_event,
    )

    assert acknowledged == ["0xabc"]
    assert websocket.sent[0]["subscription"] == {
        "type": "userFills",
        "user": "0xabc",
        "aggregateByTime": False,
    }


def test_user_fills_subscriptions_change_only_when_the_wallet_set_changes() -> None:
    subscriptions = UserFillsSubscriptions(["0xAAA", "0xbbb", "0xaaa", " "])

    assert subscriptions.wallets == ("0xaaa", "0xbbb")
    assert subscriptions.update(["0xBBB", "0xaaa"]) is False
    assert subscriptions.changed.is_set() is False
    assert subscriptions.update(["0xbbb"]) is True
    assert subscriptions.changed.is_set() is True
    assert subscriptions.wallets == ("0xbbb",)


class QueuedWebSocket:
    """WebSocket fed by the test: recv waits for the next pushed message."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []

    async def send(self, value: str) -> None:
        self.sent.append(json.loads(value))

    async def recv(self) -> str:
        return await self.incoming.get()

    def push(self, message: dict[str, object]) -> None:
        self.incoming.put_nowait(json.dumps(message))


def subscribe_response(user: str) -> dict[str, object]:
    return {
        "channel": "subscriptionResponse",
        "data": {"method": "subscribe", "subscription": {"type": "userFills", "user": user}},
    }


async def eventually(condition: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=1)


@pytest.mark.asyncio
async def test_stream_user_fills_applies_wallet_changes_on_the_open_connection(
    monkeypatch,
) -> None:
    websocket = QueuedWebSocket()
    connections: list[QueuedWebSocket] = []

    def connect(*_args: object, **_kwargs: object) -> ScriptedConnection:
        connections.append(websocket)
        return ScriptedConnection(websocket)

    monkeypatch.setattr(hyperliquid_ws_client.websockets, "connect", connect)
    subscriptions = UserFillsSubscriptions(["0xAAA", "0xbbb"])
    stop_event = asyncio.Event()
    acknowledged: list[str] = []

    async def on_subscribed(wallet_address: str) -> None:
        acknowledged.append(wallet_address)

    async def on_message(_message: dict[str, object]) -> None:
        return None

    stream = asyncio.create_task(
        stream_user_fills(
            settings=SimpleNamespace(hyperliquid_ws_url="wss://example.test/ws"),
            subscriptions=subscriptions,
            on_message=on_message,
            on_subscribed=on_subscribed,
            stop_event=stop_event,
        )
    )
    websocket.push(subscribe_response("0xaaa"))
    websocket.push(subscribe_response("0xbbb"))
    await eventually(lambda: acknowledged == ["0xaaa", "0xbbb"])

    assert subscriptions.update(["0xbbb", "0xccc"]) is True
    await eventually(lambda: len(websocket.sent) == 4)
    # A late answer for the dropped wallet is no acknowledgement.
    websocket.push(subscribe_response("0xaaa"))
    websocket.push(subscribe_response("0xccc"))
    await eventually(lambda: acknowledged[-1] == "0xccc")

    # A wallet that comes back is subscribed and acknowledged again.
    assert subscriptions.update(["0xbbb", "0xccc", "0xaaa"]) is True
    await eventually(lambda: len(websocket.sent) == 5)
    websocket.push(subscribe_response("0xaaa"))
    await eventually(lambda: acknowledged[-1] == "0xaaa")

    stop_event.set()
    await asyncio.wait_for(stream, timeout=1)

    assert len(connections) == 1
    assert [(message["method"], message["subscription"]["user"]) for message in websocket.sent] == [
        ("subscribe", "0xaaa"),
        ("subscribe", "0xbbb"),
        ("unsubscribe", "0xaaa"),
        ("subscribe", "0xccc"),
        ("subscribe", "0xaaa"),
    ]
    assert acknowledged == ["0xaaa", "0xbbb", "0xccc", "0xaaa"]


class HeartbeatWebSocket:
    """WebSocket that stays silent until pinged, answering only when configured to."""

    def __init__(self, *, answer_pings: bool) -> None:
        self.answer_pings = answer_pings
        self.incoming: asyncio.Queue[str] = asyncio.Queue()
        self.sent: list[dict[str, object]] = []

    async def send(self, value: str) -> None:
        message = json.loads(value)
        self.sent.append(message)
        if self.answer_pings and message == {"method": "ping"}:
            self.incoming.put_nowait(json.dumps({"channel": "pong"}))

    async def recv(self) -> str:
        return await self.incoming.get()


@pytest.mark.asyncio
async def test_receive_messages_raises_when_the_heartbeat_ping_goes_unanswered() -> None:
    websocket = HeartbeatWebSocket(answer_pings=False)

    with pytest.raises(HyperliquidWebSocketError, match="heartbeat"):
        async for _message in receive_messages(
            websocket,
            stop_event=asyncio.Event(),
            heartbeat_seconds=0.01,
            pong_timeout_seconds=0.01,
        ):
            pass

    assert websocket.sent == [{"method": "ping"}]


@pytest.mark.asyncio
async def test_receive_messages_keeps_an_answering_connection_open() -> None:
    websocket = HeartbeatWebSocket(answer_pings=True)
    stop_event = asyncio.Event()
    received: list[dict[str, object]] = []

    async for message in receive_messages(
        websocket,
        stop_event=stop_event,
        heartbeat_seconds=0.01,
        pong_timeout_seconds=0.05,
    ):
        received.append(message)
        if len(received) == 3:
            stop_event.set()

    assert received == [{"channel": "pong"}] * 3
    assert websocket.sent == [{"method": "ping"}] * 3
