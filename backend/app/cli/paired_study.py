"""Start a new paper pair, export the frozen window and compare it offline."""

import argparse
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.services.decision_history import canonical, digest
from app.services.paired_report import report
from app.services.paired_study import RETAINED, ROUNDING, export, start


async def run(args: argparse.Namespace, *, version: str = ROUNDING) -> None:
    if args.command == "report":
        envelope = json.loads(args.file.read_text(encoding="utf-8"))
        if digest(envelope["study"]) != envelope["hash"]:
            raise ValueError("Invalid study digest")
        print(canonical(report(envelope["study"], version=version)))
        return
    settings = get_settings()
    factory = get_sessionmaker(settings)
    if not factory:
        raise ValueError("Research database required")
    async with factory() as session:
        if args.command == "start":
            async with session.begin():
                hours = args.hours if version == RETAINED else None
                entry = await start(
                    session, settings, args.balance_usd, args.days, version=version, hours=hours
                )
                assert entry.payload
                summary = {
                    "id": entry.id,
                    "hash": entry.payload["hash"],
                    **({"timeoutHours": hours} if hours else {}),
                    **{
                        key: entry.payload["protocol"][key]
                        for key in ("accounts", "balance", "start", "end")
                    },
                }
            print(canonical(summary))
            return
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        study = await export(session, args.study, version=version)
    fingerprint = digest(study)
    with args.file.open("x", encoding="utf-8") as file:
        file.write(canonical({"study": study, "hash": fingerprint}))
    print(fingerprint)


def main(version: str) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    enroll = commands.add_parser("start", help="Create and enable two fresh paper accounts")
    enroll.add_argument("--balance-usd", required=True, type=Decimal)
    enroll.add_argument("--days", type=int, default=7)
    if version == RETAINED:
        enroll.add_argument("--hours", type=int, choices=(24, 72), required=True)
    freeze = commands.add_parser("export")
    freeze.add_argument("--study", required=True, type=UUID)
    freeze.add_argument("--file", required=True, type=Path)
    compare = commands.add_parser("report")
    compare.add_argument("--file", required=True, type=Path)
    asyncio.run(run(parser.parse_args(), version=version))
