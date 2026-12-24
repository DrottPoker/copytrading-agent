"""Hyperliquid's published daily files of the fills that apps routed for their users.

Hyperliquid documents the files with its builder codes. A builder is the app, for
example a wallet, that sent the order. Each file holds one app's fills of one UTC
day as lz4-compressed CSV, and is published a day or more after the day ended.
"""

import asyncio
from datetime import date

import httpx

from app.core.config import Settings

REQUEST_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 1.0
# The largest file of a wallet app is about 5 MB. The cap bounds the memory one can take.
MAX_FILE_BYTES = 64 * 1024 * 1024
# The storage answers 403 for a file that does not exist.
MISSING_FILE_STATUSES = frozenset({403, 404})


class HyperliquidBuilderFillsError(RuntimeError):
    pass


class HyperliquidBuilderFillsClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._client = httpx.AsyncClient(timeout=60, transport=transport)

    async def __aenter__(self) -> HyperliquidBuilderFillsClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._client.aclose()

    async def get_day(self, builder: str, day: date) -> bytes | None:
        """One app's compressed fills of a day, or None when no file is published."""

        url = f"{self.base_url}/{builder.lower()}/{day:%Y%m%d}.csv.lz4"
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            try:
                return await self._download(url)
            except httpx.TransportError, httpx.HTTPStatusError:
                if attempt == REQUEST_ATTEMPTS:
                    raise
                await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)
        raise AssertionError("unreachable")

    async def _download(self, url: str) -> bytes | None:
        async with self._client.stream("GET", url) as response:
            if response.status_code in MISSING_FILE_STATUSES:
                return None
            response.raise_for_status()
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content += chunk
                if len(content) > MAX_FILE_BYTES:
                    raise HyperliquidBuilderFillsError(
                        f"Builder fills file is larger than {MAX_FILE_BYTES} bytes: {url}"
                    )
            return bytes(content)

    @property
    def base_url(self) -> str:
        configured = self.settings.discovery_hyperliquid_builder_fills_url
        if configured:
            return configured.rstrip("/")
        network = "Testnet" if self.settings.hyperliquid_network == "testnet" else "Mainnet"
        return f"https://stats-data.hyperliquid.xyz/{network}/builder_fills"
