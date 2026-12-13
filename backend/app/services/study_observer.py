"""Read public activity for a fixed cohort without touching ingestion or trading."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperCopyFill, WatchedWallet
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.decision_study import millis, number
from app.services.fill_import_service import external_fill_id
from app.services.live_exchange_fetch import fetch_live_fills_by_time, fetch_live_funding_by_time
from app.services.live_exchange_parsing import parse_live_funding_payment
from app.services.paper_funding import fetch_rates
from app.services.ranking_study import HOUR
from app.services.risk_quotes import QuoteCache


def clock() -> int:
    return millis(datetime.now(UTC))


async def observe_wallet(
    client: HyperliquidClient,
    address: str,
    since: int,
    through: int,
    *,
    include_funding: bool = True,
) -> dict[str, Any]:
    fills = []
    funding = []
    issues = set()
    try:
        trades = await fetch_live_fills_by_time(client, user=address, start_time_ms=since)
        payments = (
            await fetch_live_funding_by_time(client, user=address, start_time_ms=since)
            if include_funding
            else None
        )
        for page in (trades, payments):
            if page is not None and not page.complete:
                issues.add("source_unavailable" if page.error else "truncated_page")
        for raw in trades.fills:
            if not since <= int(raw["time"]) < through:
                continue
            if raw.get("feeToken") != "USDC" or raw.get("dir") not in {
                "Open Long",
                "Close Long",
                "Open Short",
                "Close Short",
                "Long > Short",
                "Short > Long",
            }:
                issues.add("unsupported_fill")
                continue
            fills.append(
                {
                    "id": external_fill_id(raw),
                    "time": int(raw["time"]),
                    "side": raw["side"],
                    "coin": str(raw["coin"]),
                    "dir": raw["dir"],
                    "price": number(raw["px"]),
                    "size": number(raw["sz"]),
                    "startPosition": number(raw["startPosition"]),
                    "fee": number(raw["fee"]),
                }
            )
        for payment in payments.payments if payments else ():
            if not since <= int(payment["time"]) < through:
                continue
            parsed = parse_live_funding_payment(payment, account_key=address)
            if not parsed:
                issues.add("invalid_payment")
                continue
            funding.append(
                {
                    "id": parsed["exchange_event_id"],
                    "time": int(payment["time"]),
                    "coin": parsed["coin"],
                    "amount": number(parsed["amount_usd"]),
                }
            )
    except TypeError, KeyError, ValueError, ArithmeticError, OverflowError:
        issues.add("invalid_source_data")
    return {"issues": sorted(issues), "fills": fills, "funding": funding}


async def observe(
    client: HyperliquidClient, study: dict[str, Any], since: int, coins: set[str]
) -> dict[str, Any]:
    if client.settings.hyperliquid_network != study["frame"]["network"]:
        raise ValueError("Study network changed")
    through = min(clock(), study["end"])
    if through <= since:
        raise ValueError("Observation window is empty")
    wallets = {}
    ranking = "ranking" in study
    addresses = study["selected"] + study["controls"]
    for address in sorted(addresses) if ranking else addresses:
        record = await observe_wallet(client, address, since, through, include_funding=not ranking)
        wallets[address] = record
        coins.update(fill["coin"] for fill in record["fills"])
    quotes = await QuoteCache().fetch(client, coins, ttl=30) if coins else {}
    marks = {
        coin: {
            "mark": q.mark,
            **({"oracle": q.oracle} if ranking else {}),
            "at": millis(q.source_at or q.requested_at),
            "received": millis(q.received_at),
        }
        for coin, q in quotes.items()
        if coin in coins and q.mark and q.mark > 0
    }
    return {
        "since": since,
        "through": through,
        "wallets": wallets,
        "marks": marks,
        "missingQuotes": sorted(coins - set(marks)),
    }


async def ranking_observation(
    client: HyperliquidClient, header: dict[str, Any], through: int, last: int, coins: set[str]
) -> dict[str, Any]:
    since = max(header["start"], through - 1000)
    batch = await observe(client, header, since, coins)
    now = batch["through"]
    if now <= through:
        raise ValueError("Observation time did not advance")
    # Read the settled rate on the first two passes after each UTC hour.
    hour = now // HOUR * HOUR
    if coins and hour > header["start"] and now - hour <= 2 * header["intervalMs"]:
        when = datetime.fromtimestamp(hour / 1000, UTC)
        rates = await fetch_rates(client, {c: when for c in sorted(coins)})
        batch["rates"] = {str(hour): {c: r[when] for c, r in rates.items() if when in r}}
    batch["observed"] = clock()
    if batch["observed"] <= last or batch["observed"] < now:
        raise ValueError("Invalid receipt clock")
    return batch


async def paper_orders(
    session: AsyncSession, study: dict[str, Any], since: int, through: int
) -> list[dict[str, Any]]:
    fill = PaperCopyFill
    rows = await session.execute(
        select(
            fill.id,
            fill.account_key,
            fill.balance_epoch,
            fill.source_wallet,
            fill.source_fill_id,
            fill.sequence_index,
            fill.action,
            fill.coin,
            fill.side,
            fill.price,
            fill.size,
            fill.fee_usd,
            fill.skipped_reason,
            fill.filled_at,
            fill.created_at,
        )
        .where(
            fill.source_wallet.in_(study["selected"] + study["controls"]),
            fill.created_at >= datetime.fromtimestamp(since / 1000, UTC),
            fill.created_at < datetime.fromtimestamp(through / 1000, UTC),
        )
        .order_by(fill.created_at, fill.id)
    )
    return [dict(row, time=millis(row["created_at"])) for row in rows.mappings()]


async def inactive_wallets(session: AsyncSession, study: dict[str, Any]) -> dict[str, str]:
    addresses = study["selected"] + study["controls"]
    result = await session.execute(
        select(
            WatchedWallet.address,
            WatchedWallet.enabled,
            WatchedWallet.archived_at,
            WatchedWallet.polling_tier,
        ).where(WatchedWallet.address.in_(addresses))
    )
    states = {address: "removed" for address in addresses}
    for address, enabled, archived, tier in result:
        if archived:
            states[address] = "archived"
        elif not enabled:
            states[address] = "disabled"
        elif tier == "cooldown":
            states[address] = "cooldown"
        else:
            del states[address]
    return states
