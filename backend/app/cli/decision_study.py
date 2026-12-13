"""Freeze a cohort, observe it explicitly, and replay the recorded evidence offline."""

import argparse
import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.decision_history import canonical, digest
from app.services.decision_study import SCHEMA, freeze_study, replay
from app.services.study_observer import clock, inactive_wallets, observe, paper_orders


def append(path: Path, payload: dict[str, Any], previous: str | None = None) -> str:
    row = {"previous": previous, "payload": payload}
    fingerprint = digest(row)
    with path.open("x" if previous is None else "a", encoding="utf-8") as stream:
        stream.write(canonical(dict(row, fingerprint=fingerprint)) + "\n")
    return fingerprint


def records(path: Path) -> Iterator[tuple[dict[str, Any], str]]:
    previous = None
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            row = json.loads(line)
            fingerprint = row.pop("fingerprint")
            if not line.endswith("\n") or row["previous"] != previous or fingerprint != digest(row):
                raise ValueError(f"Damaged study record {index}")
            if index == 1 and row["payload"]["schema"] != SCHEMA:
                raise ValueError("Missing or unsupported study header")
            previous = fingerprint
            yield row["payload"], fingerprint
    if not previous:
        raise ValueError("Missing or unsupported study header")


def load(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    stream = records(path)
    header, previous = next(stream)
    batches = []
    for batch, fingerprint in stream:
        previous = fingerprint
        batches.append(batch)
    return header, batches, previous


async def run(args: argparse.Namespace) -> None:
    path = args.file
    if args.command == "replay":
        header, batches, _ = load(path)
        if "ranking" in header:
            raise ValueError("Use ranking_study for a ranking file")
        cutoff = (
            args.as_of
            if args.as_of is not None
            else (batches[-1]["observed"] if batches else header["start"]) + 1
        )
        print(canonical(replay(header, batches, as_of=cutoff)))
        return
    settings = get_settings()
    factory = get_sessionmaker(settings)
    if not factory:
        raise ValueError("Database required for recording")
    if args.command == "freeze":
        async with factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            header = await freeze_study(
                session,
                start=datetime.now(UTC),
                horizon=timedelta(days=args.horizon_days),
                controls=args.controls,
                seed=args.seed,
                interval=args.interval_seconds,
            )
        print(append(path, header))
        return
    header, batches, previous = load(path)
    if "ranking" in header:
        raise ValueError("Use ranking_study for a ranking file")
    coins = {
        fill["coin"]
        for batch in batches
        for record in batch["wallets"].values()
        for fill in record["fills"]
    }
    through = batches[-1]["through"] if batches else header["start"]
    async with HyperliquidClient(settings) as client:
        while through < header["end"]:
            since = max(header["start"], through - 1000)
            batch = await observe(client, header, since, coins)
            through = batch["through"]
            async with factory() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                batch["inactive"] = await inactive_wallets(session, header)
                batch["paperOrders"] = await paper_orders(session, header, since, through)
            batch["observed"] = clock()
            if batch["observed"] < through or (
                batches and batch["observed"] < batches[-1]["observed"]
            ):
                raise ValueError("Observation clock moved backwards")
            previous = append(path, batch, previous)
            batches = [batch]
            print(previous, flush=True)
            if args.once or through >= header["end"]:
                return
            await asyncio.sleep(min(header["intervalMs"], max(0, header["end"] - clock())) / 1000)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("--horizon-days", type=int, default=14)
    freeze.add_argument("--controls", type=int, default=10)
    freeze.add_argument("--seed", type=int, default=7)
    freeze.add_argument("--interval-seconds", type=int, default=300)
    observer = commands.add_parser("observe")
    observer.add_argument("--once", action="store_true")
    offline = commands.add_parser("replay")
    offline.add_argument(
        "--as-of", type=int, help="Exclusive observation time in Unix milliseconds"
    )
    for command in (freeze, observer, offline):
        command.add_argument("--file", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
