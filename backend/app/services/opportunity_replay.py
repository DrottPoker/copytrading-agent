"""Isolated, fixed-request sensitivity analysis. No session or exchange writes."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.core.config import Settings
from app.services.copy_outcomes import ENTRY_FILL_ACTIONS, ENTRY_PLANNED_ACTIONS
from app.services.copy_risk_rules import AccountLossState, account_loss_breach, hard_stop_breached
from app.services.paper_execution_simulator import (
    OrderBook,
    funding_payment,
    ioc_limit_price,
    simulate_ioc_fill,
)
from app.services.paper_liquidity import current_book, decode_levels, encode_levels
from app.services.trading_core import EntryExposure, entry_exposure_room, entry_sizing_limits

D = Decimal
ZERO = D(0)
Row = dict[str, Any]


class MissingEvidence(Exception):
    pass


@dataclass
class Holding:
    source: str
    coin: str
    side: str
    qty: Decimal
    entry: Decimal
    mark: Decimal
    leverage: Decimal

    @property
    def signed(self) -> Decimal:
        return self.qty if self.side == "long" else -self.qty


class Branch:
    def __init__(self, state: Row, settings: Settings):
        self.settings = settings
        self.cash = D(state["cash"])
        self.holdings: dict[tuple[str, str, str], Holding] = {}
        for item in state["inventory"]:
            if item.get("pendingClose") or not item.get("mark"):
                raise MissingEvidence("incomplete_inventory")
            pos = Holding(
                item["source"],
                item["coin"],
                item["side"],
                D(item["size"]),
                D(item["entry"]),
                D(item["mark"]),
                D(item["leverage"]),
            )
            self.holdings[(pos.source, pos.coin, pos.side)] = pos
        self.peak = D(state.get("peak") or self.equity())
        self.paused = bool(
            state.get("exitOnly") or state.get("ledgerBlocked") or not state["enabled"]
        )
        self.latched = self.paused
        self.depth: dict[tuple[str, int, bool], Decimal] = {}
        self.displaced: list[Row] = []
        self.executions: list[Row] = []
        self.history: list[tuple[datetime, Decimal]] = []

    def equity(self) -> Decimal:
        return self.cash + sum(
            (p.signed * (p.mark - p.entry) for p in self.holdings.values()), ZERO
        )

    def risk(self, at: datetime) -> None:
        value = self.equity()
        self.peak = max(value, self.peak)
        self.history.append((at, value))
        if not self.settings.paper_copy_loss_limits_enabled:
            return

        def loss(days: int) -> Decimal:
            ref = next((v for t, v in self.history if t >= at - timedelta(days=days)), value)
            return max(ZERO, 1 - value / ref) if ref > 0 else ZERO

        state = AccountLossState(loss(1), loss(7), 1 - value / self.peak if self.peak > 0 else ZERO)
        breach = account_loss_breach(state, settings=self.settings)
        self.latched = (
            self.latched
            or hard_stop_breached(state, settings=self.settings)
            or bool(breach and breach.latching)
        )
        self.paused = self.latched or bool(breach)

    def block(self, event: Row, notional: Decimal) -> str | None:
        if self.paused:
            return "loss_pause"
        holdings = list(self.holdings.values())
        if any(
            p.coin == event["coin"] and (p.source != event["source"] or p.side != event["side"])
            for p in holdings
        ):
            return "market_conflict"
        equity = self.equity()
        margin = sum((p.qty * p.entry / p.leverage for p in holdings), ZERO)
        if margin + notional / D(event["leverage"]) > equity:
            return "margin"
        exposure = EntryExposure(
            source_usd=sum((p.qty * p.mark for p in holdings if p.source == event["source"]), ZERO),
            account_usd=sum((p.qty * p.mark for p in holdings), ZERO),
            side_net_usd=sum((p.signed * p.mark for p in holdings), ZERO)
            * (1 if event["side"] == "long" else -1),
            coin_usd=sum((p.qty * p.mark for p in holdings if p.coin == event["coin"]), ZERO),
        )
        room, reason = entry_exposure_room(
            limits=entry_sizing_limits(self.settings),
            allocation_usd=equity * D(event["research"]["allocation"]),
            account_equity_usd=equity,
            exposure=exposure,
        )
        return reason if notional > room else None

    def simulate(self, event: Row, at: datetime, *, target: bool) -> None:
        key = event["source"], event["coin"], event["side"]
        pos = self.holdings.get(key)
        opening = event["plan"] in ENTRY_PLANNED_ACTIONS or event["action"] in ENTRY_FILL_ACTIONS
        if not opening and not pos:
            return
        if event["action"] == "liquidation":
            raise MissingEvidence("liquidation_path")
        if opening:
            if not event.get("request") or not event.get("leverage"):
                raise MissingEvidence("missing_order_size")
            qty = D(event["request"])
        else:
            assert pos is not None
            if not event.get("closeRatio"):
                raise MissingEvidence("unknown_exit_fraction")
            qty = pos.qty * min(D(1), D(event["closeRatio"]))
        market = event.get("nextBook" if target else "book")
        if not market or not market.get("received") or not market.get("exchange"):
            raise MissingEvidence("missing_depth")
        receipt = datetime.fromisoformat(market["received"])
        if target and (
            receipt < at
            or market["exchange"] < int(at.timestamp() * 1000)
            or receipt - at
            > timedelta(seconds=self.settings.trading_copy_market_price_cache_stale_seconds)
        ):
            raise MissingEvidence("no_timely_followup")
        book = OrderBook(
            decode_levels(market["bids"]),
            decode_levels(market["asks"]),
            market["exchange"],
            receipt,
        )
        if not current_book(book, self.settings, receipt if target else at):
            raise MissingEvidence("stale_depth")
        buy = (event["side"] == "long") == opening
        reference = (event.get("execution") or {}).get("observedPrice") or (
            event.get("research") or {}
        ).get("mid")
        if not reference:
            raise MissingEvidence("missing_price_reference")
        limit = ioc_limit_price(
            D(reference), is_buy=buy, slippage_bps=self.settings.live_trading_limit_slippage_bps
        )
        if opening and (reason := self.block(event, qty * D(reference))):
            self.displaced.append({"id": event["id"], "reason": reason})
            return
        index = (event["coin"], market["exchange"], buy)
        used = self.depth.get(index, ZERO)
        levels = decode_levels(encode_levels(book.asks if buy else book.bids, used))
        if not levels:
            raise MissingEvidence("unknown_depth")
        result = simulate_ioc_fill(
            OrderBook(levels, levels), is_buy=buy, size=qty, limit_price=limit
        )
        if not result.average_price:
            self.displaced.append({"id": event["id"], "reason": "ioc_unfilled"})
            return
        price = result.average_price
        qty = result.filled_size
        self.depth[index] = used + qty
        rate = (event.get("research") or {}).get("feeRate")
        if rate is None:
            raise MissingEvidence("missing_fee_rate")
        self.cash -= qty * price * D(rate)
        if opening:
            if pos:
                pos.entry = (pos.qty * pos.entry + qty * price) / (pos.qty + qty)
                pos.qty += qty
            else:
                self.holdings[key] = Holding(*key, qty, price, D(reference), D(event["leverage"]))
        else:
            assert pos is not None
            self.cash += qty * (price - pos.entry) * (1 if pos.side == "long" else -1)
            pos.qty -= qty
            if not pos.qty:
                del self.holdings[key]
        self.executions.append({"id": event["id"], "price": price, "size": qty})


def replay_miss(manifest: Row, miss: str, settings: Settings) -> Row:
    """Compare the recorded end with an independent branch through that same horizon."""
    rows = manifest["events"]
    target = next((r for r in rows if r["id"] == miss), None)
    if not target or target["action"] != "skip" or not target["opening"]:
        raise ValueError("Select a skipped opening ID")
    start = datetime.fromisoformat(target["recorded"])
    points = manifest["points"]
    before = [p for p in points if datetime.fromisoformat(p["at"]) < start]
    after = [p for p in points if datetime.fromisoformat(p["at"]) >= start]
    try:
        if not before or not after:
            raise MissingEvidence("missing_window")
        base = before[-1]
        if base["state"]["equity"] is None or base["state"].get("pending"):
            raise MissingEvidence("incomplete_baseline")
        if any(p["policy"] != target["policy"] for p in [base, *after]):
            raise MissingEvidence("policy_change")
        branch = Branch(base["state"], settings)
        branch.history = [
            (datetime.fromisoformat(p["at"]), D(p["state"]["equity"]))
            for p in before
            if p["state"]["equity"] is not None
        ]
        previous = datetime.fromisoformat(base["at"])
        end = datetime.fromisoformat(after[-1]["at"])
        timeline = [(datetime.fromisoformat(p["at"]), 1, p["state"]) for p in after]
        timeline.extend(
            (datetime.fromisoformat(e["recorded"]), 0, e)
            for e in rows
            if previous < datetime.fromisoformat(e["recorded"]) <= end
        )
        next_hour = previous.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        available = None
        last_sample = previous
        for at, kind, row in sorted(timeline, key=lambda item: item[:2]):
            if available and at < available:
                raise MissingEvidence("intervening_event")
            while next_hour <= at:
                for pos in branch.holdings.values():
                    payment = (
                        manifest.get("rates", {})
                        .get(str(int(next_hour.timestamp())), {})
                        .get(pos.coin)
                    )
                    if payment is None:
                        raise MissingEvidence("missing_funding")
                    branch.cash += funding_payment(
                        side=pos.side,
                        size=pos.qty,
                        price=D(payment["price"]),
                        rate=D(payment["rate"]),
                    )
                next_hour += timedelta(hours=1)
            if kind:
                if row["equity"] is None or at - last_sample > timedelta(
                    seconds=2 * manifest["interval"]
                ):
                    raise MissingEvidence("observation_gap")
                last_sample = at
                marks = {p["coin"]: p["mark"] for p in row["inventory"]} | row.get("marks", {})
                for pos in branch.holdings.values():
                    if not marks.get(pos.coin):
                        raise MissingEvidence("missing_mark")
                    pos.mark = D(marks[pos.coin])
                if not row["enabled"] or row.get("ledgerBlocked"):
                    raise MissingEvidence("account_state_changed")
                branch.risk(at)
                continue
            if row["policy"] != target["policy"]:
                raise MissingEvidence("policy_change")
            is_target = row["id"] == miss
            if at < start:
                if row["action"] == "skip":
                    continue
                raise MissingEvidence("baseline_predates_other_orders")
            if row["action"] == "skip" and not is_target and row["lifecycle"] != miss:
                continue
            branch.simulate(row, at, target=is_target)
            if is_target and row.get("nextBook"):
                available = datetime.fromisoformat(row["nextBook"]["received"])
                if available >= next_hour:
                    raise MissingEvidence("funding_boundary_during_followup")
        if not any(item["id"] == miss for item in branch.executions):
            raise MissingEvidence("no_alternative_fill")
        actual = D(after[-1]["state"]["equity"])
        return {
            "miss": miss,
            "until": end,
            "actual": actual,
            "branch": branch.equity(),
            "difference": branch.equity() - actual,
            "executions": branch.executions,
            "displaced": branch.displaced,
            "openPositions": len(branch.holdings),
        }
    except MissingEvidence as exc:
        return {"miss": miss, "difference": None, "issue": str(exc)}
