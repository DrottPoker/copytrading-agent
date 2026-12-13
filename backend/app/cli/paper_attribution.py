"""Export one immutable research input and replay individual misses without a database."""

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models import CopyPolicy, PaperAttributionPoint, PaperFundingHour, PaperTradingAccount
from app.db.session import get_sessionmaker
from app.services.copy_policy import COPY_ENGINE_VERSION, policy_fingerprint
from app.services.decision_history import canonical, digest
from app.services.opportunity_replay import replay_miss
from app.services.paper_opportunities import events, execution_stats


async def export(session: AsyncSession, account: PaperTradingAccount) -> dict[str, Any]:
    p = PaperAttributionPoint
    points = list(
        await session.scalars(
            select(p)
            .where(p.account_key == account.key, p.balance_epoch == account.balance_epoch)
            .order_by(p.observed_at, p.id)
        )
    )
    if not points:
        raise ValueError("No sampled attribution history for this account epoch")
    end = points[-1].observed_at
    rows = await events(session, account.key, account.balance_epoch, until=end, books=True)
    policies = await session.scalars(
        select(CopyPolicy).where(
            CopyPolicy.fingerprint.in_({point.policy for point in points if point.policy})
        )
    )
    terms = {
        item.fingerprint: {"engine": item.engine_version, "settings": item.settings}
        for item in policies
    }
    h = PaperFundingHour
    rates: dict[str, dict[str, Any]] = {}
    hours = await session.scalars(
        select(h).where(
            h.boundary > points[0].observed_at,
            h.boundary <= end,
            h.observed_at <= end,
            h.checked_at <= end,
            h.coin.in_({r["coin"] for r in rows}),
        )
    )
    for hour in hours:
        if hour.oracle and hour.rate is not None:
            rates.setdefault(str(int(hour.boundary.timestamp())), {})[hour.coin] = {
                "price": hour.oracle,
                "rate": hour.rate,
            }
    return {
        "schema": 1,
        "account": account.key,
        "epoch": account.balance_epoch,
        "policies": terms,
        "events": rows,
        "rates": rates,
        "points": [
            {"at": point.observed_at, "policy": point.policy, "state": point.state}
            for point in points
        ],
        "execution": execution_stats(rows),
    }


def run_branch(manifest: dict[str, Any], miss: str) -> dict[str, Any]:
    event = next((r for r in manifest["events"] if r["id"] == miss), None)
    if event is None:
        raise ValueError("Unknown decision ID")
    policy = manifest["policies"].get(event["policy"])
    if (
        not policy
        or policy["engine"] != COPY_ENGINE_VERSION
        or policy_fingerprint(policy["engine"], policy["settings"]) != event["policy"]
    ):
        raise ValueError("Replay requires the recorded engine and policy")
    fields = Settings.model_fields
    values = {
        k: TypeAdapter(fields[k].annotation or Any).validate_python(v)
        for k, v in policy["settings"].items()
        if k in fields
    }
    settings = Settings.model_construct(**values)
    interval = policy["settings"].get("paper_copy_equity_snapshot_seconds")
    if interval is None:
        raise ValueError("Sampling interval missing from policy")
    return replay_miss(dict(manifest, interval=int(interval)), miss, settings)


async def run(args: argparse.Namespace) -> None:
    if args.command == "replay":
        envelope = json.loads(args.file.read_text(encoding="utf-8"))
        manifest = envelope["manifest"]
        if manifest["schema"] != 1 or envelope["hash"] != digest(manifest):
            raise ValueError("Invalid manifest or digest")
        print(canonical(run_branch(manifest, args.miss)))
        return
    factory = get_sessionmaker(get_settings())
    if not factory:
        raise ValueError("Export requires a database")
    async with factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        account = await session.get(PaperTradingAccount, args.account)
        if account is None:
            raise ValueError("Unknown paper account")
        manifest = await export(session, account)
    with args.file.open("x", encoding="utf-8") as file:
        file.write(canonical({"manifest": manifest, "hash": digest(manifest)}))
    print(
        canonical(
            {
                "execution": manifest["execution"],
                "skippedOpenings": [
                    r["id"] for r in manifest["events"] if r["action"] == "skip" and r["opening"]
                ],
            }
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("export")
    freeze.add_argument("--account", required=True)
    replay = commands.add_parser("replay")
    replay.add_argument("--miss", required=True)
    for command in (freeze, replay):
        command.add_argument("--file", required=True, type=Path)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
