"""Freeze a cohort before the outcome window. Replay only observed evidence."""

import json
import random
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ScoreRun, ScoreRunMember, SelectionFrame
from app.services.decision_history import canonical, digest
from app.services.source_fill_ordering import source_fill_order_key

ZERO = Decimal(0)
SCHEMA = 1


def millis(when: datetime) -> int:
    if when.tzinfo is None:
        raise ValueError("An explicit UTC offset is required")
    return int(when.timestamp() * 1000)


async def freeze_study(
    session: AsyncSession,
    *,
    start: datetime,
    horizon: timedelta,
    controls: int,
    seed: int,
    interval: int,
    ranked_universe: bool = False,
) -> dict[str, Any]:
    """Take a committed selection strictly before the first eligible event."""
    start_ms = millis(start)
    boundary = datetime.fromtimestamp(start_ms / 1000, UTC)
    if horizon.total_seconds() <= 0 or controls < 0 or interval <= 0:
        raise ValueError("Invalid study window, control count or sampling interval")
    frame = await session.scalar(
        select(SelectionFrame)
        .where(SelectionFrame.observed_at < boundary, SelectionFrame.effective_at < boundary)
        .order_by(SelectionFrame.observed_at.desc(), SelectionFrame.id.desc())
        .limit(1)
    )
    if frame is None:
        raise ValueError(
            "No earlier selection frame. Enable decision history and collect a full run."
        )
    if frame.fingerprint != digest(frame.state):
        raise ValueError("Selection fingerprint mismatch")
    eligible = frame.state["eligible"]
    selected = sorted(w for w, row in frame.state["sources"].items() if row["active"])
    if not ranked_universe and (not selected or not set(selected).issubset(eligible)):
        raise ValueError("No complete active cohort")
    if ranked_universe:
        selected = sorted(eligible, key=lambda wallet: eligible[wallet]["eligibleRank"])[:10]
        controls = len(eligible) - len(selected)
    others = sorted(set(eligible) - set(selected))
    sample = (
        others
        if ranked_universe
        else sorted(random.Random(seed).sample(others, min(controls, len(others))))
    )
    # Never substitute a different wallet for a missing history.
    group = selected + sample
    run_ids = {UUID(eligible[w]["run"]) for w in group if eligible[w]["run"]}
    generations = await session.scalars(
        select(ScoreRun).where(ScoreRun.id.in_(run_ids), ScoreRun.completed_at < frame.effective_at)
    )
    by_id = {run.id: run for run in generations}
    rows = await session.scalars(
        select(ScoreRunMember).where(
            ScoreRunMember.run_id.in_(list(by_id)), ScoreRunMember.wallet_address.in_(group)
        )
    )
    runs: dict[str, dict[str, Any]] = {}
    members = {}
    for member in rows:
        run = by_id[member.run_id]
        address = member.wallet_address
        if eligible[address]["run"] != str(run.id):
            continue
        if member.score != Decimal(eligible[address]["score"]):
            raise ValueError("Score differs from its recorded generation")
        runs[str(run.id)] = {
            "cutoff": run.cutoff_at,
            "completed": run.completed_at,
            "policy": run.policy,
            "inputs": run.inputs,
        }
        issues = []
        if run.policy != frame.state["policy"]:
            issues.append("policy_changed")
        if start_ms - millis(run.cutoff_at) > 2000 * run.inputs["scoreIntervalSeconds"]:
            issues.append("stale_score")
        members[address] = {
            "admission": member.admission,
            "inputs": member.inputs,
            "issues": issues,
        }
    if any(r["inputs"]["network"] != frame.state["network"] for r in runs.values()):
        raise ValueError("Mixed networks in frozen selection")
    if not members:
        raise ValueError("No linked score runs were available before selection")
    return json.loads(
        canonical(
            {
                "schema": SCHEMA,
                "start": start_ms,
                "end": millis(start + horizon),
                "intervalMs": interval * 1000,
                "seed": seed,
                "requestedControls": controls,
                "selected": selected,
                "controls": sample,
                "frame": frame.state,
                "effective": frame.effective_at,
                "observed": frame.observed_at,
                "runs": runs,
                "members": members,
            }
        )
    )


def number(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Invalid number")
    return result


def outcome(
    study: dict[str, Any], wallet: str, observations: list[dict[str, Any]], end: int
) -> dict[str, Any]:
    start = study["start"]
    flags = set(study["members"].get(wallet, {}).get("issues", []))
    inputs = study["members"].get(wallet, {}).get("inputs", {})
    features = inputs.get("features") or {}
    metadata = inputs.get("wallet") or {}
    if not inputs:
        flags.add("missing_score_run")
    if metadata.get("unmatched_close_fill_count"):
        flags.add("historical_unmatched_exit")
    if metadata.get("preexisting_open_fill_count"):
        flags.add("historical_preexisting")
    if (
        not metadata
        or metadata.get("synced_revision") is None
        or metadata.get("synced_revision") != metadata.get("fill_revision")
    ):
        flags.add("incomplete_import")
    equity = number(features.get("current_account_value_usd") or 0)
    if equity <= 0:
        flags.add("missing_start_equity")
    fills: dict[str, dict[str, Any]] = {}
    funding: dict[str, dict[str, Any]] = {}
    marks: dict[str, dict[str, Any]] = {}
    inactive = []
    through = start
    tolerance = 2 * study["intervalMs"]
    for batch in observations:
        if wallet in batch.get("inactive", {}) and batch["observed"] < end:
            inactive.append({"at": batch["observed"], "reason": batch["inactive"][wallet]})
        record = batch["wallets"].get(wallet)
        if record is None:
            flags.add("source_unavailable")
        else:
            flags.update(record["issues"])
            if batch["since"] > through or batch["through"] - through > tolerance:
                flags.add("observation_gap")
            through = max(through, batch["through"])
            for key, rows in [("fills", fills), ("funding", funding)]:
                for event in record[key]:
                    if not start <= event["time"] < end:
                        continue
                    if not batch["since"] <= event["time"] < batch["through"]:
                        flags.add("invalid_event_time")
                        continue
                    if rows.setdefault(event["id"], event) != event:
                        flags.add("conflicting_event")
        for coin, quote in batch["marks"].items():
            if (
                start <= quote["received"] <= batch["observed"]
                and quote["received"] < end
                and quote["at"] <= quote["received"]
            ):
                if coin not in marks or marks[coin]["at"] < quote["at"]:
                    marks[coin] = quote
    if through < end:
        flags.add("incomplete_horizon")
    inventory: dict[str, Decimal] = defaultdict(Decimal)
    cash = ZERO
    fees = ZERO
    first_trade: dict[str, int] = {}
    last_trade: dict[str, int] = {}
    orders = []
    for event in sorted(
        fills.values(),
        key=lambda item: source_fill_order_key(
            {
                "timestampMs": item["time"],
                "coin": item["coin"],
                "externalFillId": item["id"],
                "rawJson": item,
            }
        ),
    ):
        coin = event["coin"]
        before = number(event["startPosition"])
        if inventory[coin] != before:
            flags.add("preexisting_position" if coin not in last_trade else "position_gap")
        if ("Close" in event["dir"] or " > " in event["dir"]) and not inventory[coin]:
            flags.add("unmatched_exit")
        size = number(event["size"])
        price = number(event["price"])
        fee = number(event["fee"])
        if size <= 0 or price <= 0 or event["side"] not in ("A", "B"):
            flags.add("invalid_fill")
            continue
        delta = size if event["side"] == "B" else -size
        inventory[coin] += delta
        first_trade.setdefault(coin, event["time"])
        last_trade[coin] = event["time"]
        fees += fee
        cash -= delta * price + fee
        orders.append(event)
    signed_funding = ZERO
    for payment in sorted(funding.values(), key=lambda x: (x["time"], x["id"])):
        if payment["coin"] not in first_trade or payment["time"] < first_trade[payment["coin"]]:
            flags.add("unmatched_funding")
        signed_funding += number(payment["amount"])
    cash += signed_funding
    for coin, qty in inventory.items():
        if not qty:
            continue
        mark = marks.get(coin)
        if (
            not mark
            or mark["at"] < last_trade[coin]
            or end - mark["at"] > tolerance
            or number(mark["mark"]) <= 0
        ):
            flags.add("missing_end_mark")
        else:
            cash += qty * number(mark["mark"])
    if not fills:
        flags.add("no_observed_entries")
    # Historical defects remain visible even if the forward path is complete.
    blocking = flags - {"historical_unmatched_exit", "historical_preexisting"}
    pnl = None if blocking - {"missing_start_equity"} else cash
    return {
        "issues": sorted(flags),
        "sourceExecutions": orders,
        "inactiveObservations": inactive,
        "fees": fees,
        "funding": signed_funding,
        "netPnl": pnl,
        "return": None if blocking else cash / equity,
        "endEquity": None if blocking else equity + cash,
    }


def replay(study: dict[str, Any], batches: list[dict[str, Any]], *, as_of: int) -> dict[str, Any]:
    """Both the exchange time and receipt must precede the replay clock."""
    if study.get("schema") != SCHEMA or as_of <= study["start"]:
        raise ValueError("Unknown schema or replay before enrollment")
    end = min(as_of, study["end"])
    visible = [item for item in batches if item["observed"] < as_of and item["since"] < end]
    previous = study["start"]
    for item in visible:
        if not (
            study["start"] <= item["since"] <= item["through"] <= item["observed"]
            and previous <= item["observed"]
        ):
            raise ValueError("Invalid observation clock")
        previous = item["observed"]
    results = {
        wallet: outcome(study, wallet, visible, end)
        for wallet in study["selected"] + study["controls"]
    }
    coverage = {}
    for name in ("selected", "controls"):
        cohort = study[name]
        values = [results[w]["return"] for w in cohort if results[w]["return"] is not None]
        coverage[name] = {
            "total": len(cohort),
            "evaluated": len(values),
            "meanReturn": sum(values, ZERO) / len(values)
            if cohort and len(values) == len(cohort)
            else None,
        }
    orders: dict[str, dict[str, Any]] = {}
    for batch in visible:
        for order in batch.get("paperOrders", []):
            if study["start"] <= order["time"] < end:
                orders.setdefault(order["id"], order)
    return json.loads(
        canonical(
            {
                "paperOrders": list(orders.values()),
                "selected": study["selected"],
                "controls": study["controls"],
                "scores": {w: study["frame"]["eligible"][w]["score"] for w in results},
                "study": digest(study),
                "observations": digest(visible),
                "asOf": as_of,
                "end": end,
                "coverage": coverage,
                "wallets": results,
            }
        )
    )
