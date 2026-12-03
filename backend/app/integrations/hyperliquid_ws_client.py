import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any

import websockets

from app.core.config import Settings

WebSocketMessageHandler = Callable[[dict[str, Any]], Awaitable[None]]
WebSocketSubscriptionHandler = Callable[[str], Awaitable[None]]
# Ping after this much silence, and treat the connection as dead when nothing,
# not even the pong, arrives within the pong timeout.
WEBSOCKET_HEARTBEAT_SECONDS = 30.0
WEBSOCKET_PONG_TIMEOUT_SECONDS = 10.0


# Returned by `receive_until_stop` when the wakeup event fired before a message.
WAKEUP = object()


class HyperliquidWebSocketError(RuntimeError):
    pass


class UserFillsSubscriptions:
    """The wallets one userFills connection follows.

    The stream sends a subscribe or unsubscribe for each changed wallet on its
    open connection, so a change neither drops the other wallets' feeds nor
    replays their snapshots.
    """

    def __init__(self, wallet_addresses: Iterable[str] = ()) -> None:
        self._wallets = normalized_wallets(wallet_addresses)
        self.changed = asyncio.Event()

    @property
    def wallets(self) -> tuple[str, ...]:
        return self._wallets

    def update(self, wallet_addresses: Iterable[str]) -> bool:
        """Follow these wallets from now on; True when the set of wallets changed."""

        wallets = normalized_wallets(wallet_addresses)
        changed = set(wallets) != set(self._wallets)
        self._wallets = wallets
        if changed:
            self.changed.set()
        return changed


async def stream_user_fills(
    *,
    settings: Settings,
    subscriptions: UserFillsSubscriptions,
    on_message: WebSocketMessageHandler,
    on_subscribed: WebSocketSubscriptionHandler | None = None,
    stop_event: asyncio.Event,
) -> None:
    if not subscriptions.wallets:
        return

    try:
        async with websockets.connect(settings.hyperliquid_ws_url, ping_interval=None) as websocket:
            subscribed: set[str] = set()
            acknowledged: set[str] = set()

            async def sync_subscriptions() -> None:
                wallets = subscriptions.wallets
                for address in sorted(subscribed - set(wallets)):
                    await websocket.send(user_fills_request("unsubscribe", address))
                    subscribed.discard(address)
                    acknowledged.discard(address)
                for address in wallets:
                    if address not in subscribed:
                        await websocket.send(user_fills_request("subscribe", address))
                        subscribed.add(address)

            subscriptions.changed.clear()
            await sync_subscriptions()
            async for message in receive_messages(
                websocket,
                stop_event=stop_event,
                wakeup=subscriptions.changed,
                on_wakeup=sync_subscriptions,
            ):
                acknowledged_wallet = user_fills_subscription_wallet(message)
                if (
                    on_subscribed is not None
                    and acknowledged_wallet in subscribed
                    and acknowledged_wallet not in acknowledged
                ):
                    acknowledged.add(acknowledged_wallet)
                    await on_subscribed(acknowledged_wallet)
                await on_message(message)
    except HyperliquidWebSocketError:
        raise
    except Exception as exc:
        raise HyperliquidWebSocketError(str(exc)) from exc


def user_fills_request(method: str, address: str) -> str:
    return json.dumps(
        {
            "method": method,
            "subscription": {
                "type": "userFills",
                "user": address,
                "aggregateByTime": False,
            },
        }
    )


async def stream_all_mids(
    *,
    settings: Settings,
    dex: str,
    on_message: WebSocketMessageHandler,
    stop_event: asyncio.Event,
) -> None:
    subscription = {"type": "allMids"}
    if dex:
        subscription["dex"] = dex

    try:
        async with websockets.connect(settings.hyperliquid_ws_url, ping_interval=None) as websocket:
            await websocket.send(
                json.dumps(
                    {
                        "method": "subscribe",
                        "subscription": subscription,
                    }
                )
            )

            async for message in receive_messages(websocket, stop_event=stop_event):
                await on_message(message)
    except HyperliquidWebSocketError:
        raise
    except Exception as exc:
        raise HyperliquidWebSocketError(str(exc)) from exc


async def receive_messages(
    websocket: Any,
    *,
    stop_event: asyncio.Event,
    heartbeat_seconds: float = WEBSOCKET_HEARTBEAT_SECONDS,
    pong_timeout_seconds: float = WEBSOCKET_PONG_TIMEOUT_SECONDS,
    wakeup: asyncio.Event | None = None,
    on_wakeup: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield JSON object messages until stop, detecting silently dead connections.

    A ping goes out after a quiet heartbeat interval. Hyperliquid answers with a
    pong message, so any message proves the connection alive; a missing answer
    raises and lets the caller reconnect instead of waiting on a dead socket.
    When ``wakeup`` is set, ``on_wakeup`` runs here, so everything the caller
    sends goes out from this one coroutine.
    """

    awaiting_pong = False
    while not stop_event.is_set():
        if wakeup is not None and wakeup.is_set():
            wakeup.clear()
            if on_wakeup is not None:
                await on_wakeup()
        try:
            raw_message = await receive_until_stop(
                websocket,
                stop_event=stop_event,
                timeout_seconds=pong_timeout_seconds if awaiting_pong else heartbeat_seconds,
                wakeup=wakeup,
            )
        except TimeoutError as exc:
            if awaiting_pong:
                raise HyperliquidWebSocketError(
                    "Hyperliquid WebSocket did not answer the heartbeat ping."
                ) from exc
            await websocket.send(json.dumps({"method": "ping"}))
            awaiting_pong = True
            continue
        if raw_message is WAKEUP:
            continue
        if raw_message is None:
            return
        awaiting_pong = False
        try:
            message = json.loads(raw_message)
        except json.JSONDecodeError as exc:
            raise HyperliquidWebSocketError("Received invalid WebSocket JSON.") from exc
        if isinstance(message, dict):
            yield message


async def receive_until_stop(
    websocket: Any,
    *,
    stop_event: asyncio.Event,
    timeout_seconds: float,
    wakeup: asyncio.Event | None = None,
) -> Any | None:
    """The next raw message, None at stop, or `WAKEUP` when ``wakeup`` fires first."""

    receive_task = asyncio.create_task(websocket.recv())
    stop_task = asyncio.create_task(stop_event.wait())
    wakeup_task = asyncio.create_task(wakeup.wait()) if wakeup is not None else None
    tasks = tuple(task for task in (receive_task, stop_task, wakeup_task) if task is not None)
    try:
        done, _pending = await asyncio.wait(
            tasks,
            timeout=timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if receive_task in done:
            return await receive_task
        if stop_task in done:
            return None
        if wakeup_task is not None and wakeup_task in done:
            return WAKEUP
        raise TimeoutError
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def user_fills_subscription_wallet(message: dict[str, Any]) -> str | None:
    channel = message.get("channel")
    data = message.get("data")
    if not isinstance(data, dict):
        return None
    if channel == "subscriptionResponse":
        if data.get("method") != "subscribe":
            return None
        subscription = data.get("subscription")
        if not isinstance(subscription, dict) or subscription.get("type") != "userFills":
            return None
        return normalized_wallet(subscription.get("user"))
    if channel == "userFills":
        return normalized_wallet(data.get("user"))
    return None


def normalized_wallet(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    wallet = value.strip().lower()
    return wallet or None


def normalized_wallets(values: Iterable[object]) -> tuple[str, ...]:
    wallets: list[str] = []
    for value in values:
        wallet = normalized_wallet(value)
        if wallet is not None and wallet not in wallets:
            wallets.append(wallet)
    return tuple(wallets)
